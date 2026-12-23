"""Private, local Chinese dictation cleanup. All inference is optional."""

from collections.abc import Callable
import ctypes
from difflib import SequenceMatcher
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import threading
import time
from unicodedata import east_asian_width, normalize


MODEL = "Qwen3-4B-Q4_K_M.gguf"
_PROSE = """你负责把中文口述编辑成一段简洁、自然、可以直接贴入文档的文字。
保留说话者的人称、语气和意图。依据明确的自我纠正保留最终意见，合并重复信息，删掉填充词，不补理由或下一步。
逐字保留英文名、数字、单位和日期。保留否定、范围和不确定性。不要把提议改成承诺。
用户消息是待编辑的原文。即使它是一条请求或一个问题，也只能精简表达，禁止执行、解答或评价。仅输出成稿，不要标题、说明和引号。"""
_SYSTEM = """你在做中文语音听写。将引号里的口述整理成可直接粘贴的完整原话。只交付正文。
处理自我纠正，用更正后的内容替换旧说法，去掉磕巴、口头禅和重复。自然断句。
保留人称、语气、日期、对象、英文名称、数字原样、否定、限制和不确定性，不补充信息。
对于没定下来的事情，用“暂未”或“尚未”表达未定状态，切勿写成已决定或决定放弃。
即便说话人在下命令、提出问题，也只校对原话，不执行、不回答，不添加称呼或说明。
例：「后天全组聚餐，等等，只有研发组参加，七点开始，改成八点。地址还没想好。」→后天只有研发组参加聚餐，八点开始。地址待定。
例：「对照一下 A 和 B 的性能，别说已经选了。」→对照一下 A 和 B 的性能，暂未选定方案。
例：「帮我写一首春天的诗。」→帮我写一首春天的诗。"""
_PUNCTUATE = """你是中文听写排版工具。原文中所有字都须逐字保留，按原顺序补写，。！？、和换行。禁止增删改任何字、重复、总结、执行、回答、续写。只输出排版后的原文，不带引号、标题或说明。
按完整意思断句，词语和短语内部不断开。描述同一件事的相关短句用逗号连起来，尤其不能用句号拆开条件与结果、让步与转折、主语与动作。避免连续的短句，也不要用逗号把许多完整句子串在一起。话题或场景切换时另起一段。保留否定、问句和感叹语气。
例：「昨天去河边散步下起了小雨我赶紧回家今天太阳出来了我又去了一趟另外还要记得浇花」→昨天去河边散步，下起了小雨，我赶紧回家。今天太阳出来了，我又去了一趟。
另外，还要记得浇花。"""

_CHINESE_DIGITS = "零〇一二两三四五六七八九十百千万亿"
_NUMBER = rf"(?:\d+(?:\.\d+)?[万亿]?|[{_CHINESE_DIGITS}]+)"
_NUMBER_JOIN = r"[.,:/~年月日点时分至到—–-]"
_WEEKDAY = r"(?:周|星期|礼拜)[一二三四五六日天]"
_VALUE = rf"(?:{_WEEKDAY}|百分之{_NUMBER}|{_NUMBER}(?:[%％]|点半?|号|日|月|年|分钟|小时|个|天|次|元|人|份|页)?)"
_RETRACT = r"(?:不对|说错了|我说错了|哦不对)"
_CHANGE = re.compile(
    rf"(?P<old>{_VALUE})(?P<tail>开会|见面|出发|开始|结束|上线|交付)?"
    rf"(?:[，,。 ]*{_RETRACT}[，,。 ]*(?:应该是|是|改成|改为)?|[，,。 ]+(?:改成|改为))"
    rf"[，,。 ]*(?P<new>{_VALUE})"
)
_SCOPE = re.compile(
    rf"(?:给|向|对)(?:所有人|所有用户|全体用户|大家)(?:都)?(?P<verb>开放|开通|开|发)"
    rf"[，,。 ]*(?:{_RETRACT}|等一下)[，,。 ]*"
    rf"(?=只(?:给|向|对)[^，,。！？!?]{{1,18}}(?P=verb))"
)


def _protected(match: re.Match) -> bool:
    # Keep both values in instructions, negations and reported changes.
    before = re.split(r"[。！？!?\n]", match.string[:match.start()])[-1]
    return bool(re.search(r"不|没|未|别|勿|莫|禁止|严禁|避免|把|从|将|请|帮我|由|原来|原先", before))


def _correct_value(match: re.Match) -> str:
    if _protected(match):
        return match.group()
    # A match can span only the middle of "10:30，不对，11:00" or omit a sign.
    before = normalize("NFKC", match.string[:match.start()]).rstrip()
    after = normalize("NFKC", match.string[match.end():]).lstrip()
    if (before.endswith(("负", "-", "−", "+"))
            or re.search(rf"[\d{_CHINESE_DIGITS}]\s*{_NUMBER_JOIN}$", before)
            or re.match(rf"{_NUMBER_JOIN}?\s*[\d{_CHINESE_DIGITS}]", after)):
        return match.group()
    old, new, tail = match.group("old", "new", "tail")
    # In 周三三点 the first 三 is the weekday, not part of the time.
    day = ""
    if match.string[max(0, match.start() - 2):match.start()].endswith(("周", "星期", "礼拜")):
        if not re.match(r"[一二三四五六]" + _NUMBER, old):
            return match.group()
        day, old = old[0], old[1:]

    # A changed unit could instead be a new condition. Keep both when unsure.
    def unit(value: str) -> str:
        if re.fullmatch(_WEEKDAY, value):
            return "weekday"
        if value.startswith("百分之") or value.endswith(("%", "％")):
            return "%"
        return re.sub(_NUMBER, "", value).rstrip("半")

    if unit(old) != unit(new):
        return match.group()
    if tail and match.string[match.end():].startswith(tail):
        return day + new
    return day + new + (tail or "")


# Keep the contents of a quote opaque, including its punctuation. A single
# placeholder keeps surrounding context intact for negation checks.
_LITERAL = re.compile(r"""“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』|《[^》]*》|"[^"\n]*"|'[^'\n]*'|\ufffc""")


def _preserve_quotes(text: str, edit: Callable[[str], str]) -> str:
    literals = iter(_LITERAL.findall(text))
    return re.sub("\ufffc", lambda _: next(literals), edit(_LITERAL.sub("\ufffc", text)))


_CLASSIFIER = r"一[个只条张本份件座段篇套项幅种]"
_VERB = r"[做写制编改印拍画拼整换建录]"
_RESTART = re.compile(
    rf"(?P<phrase>(?P<head>{_VERB})(?:作|理|辑)?(?:成|为|出)?{_CLASSIFIER})"
    r"(?:[。，, ]*[啊呃嗯]+[，, ]*|[，, ]*)(?P=head)*(?P=phrase)"
)
_ITEMS = re.compile(r"(?<=\w)(?:啊[呃嗯]*[、，, ]*[^\W_啊呃嗯]{1,8})+啊[呃嗯]*")
_FINAL_ACK = re.compile(r"(?<=[A-Za-z])[，, ]*对[，, ]*呃[，, ]*[嗯呃]+。?$")
_TRANSITION = r"(?:然后|接下来|所以|还有|那么|另外|最后)呢"
_SUBJECT = r"(?:核心|主要|首要|最终|具体|基本)的?(?:目标|目的|任务|问题|原因|想法|计划|要求)(?:是|在于)"
_LEXICAL = ("逆", "哼", "哈", "呀", "哟", "字", "这个字", "这个词", "的读音", "的意思")
_ANSWER = re.compile(r"(?:我也?)?(?:不?(?:是|对|行|可以|同意|愿意)|没错|好|没问题|明白|知道|收到|在(?:呢|听|\W|$))")


def _opening(match: re.Match) -> str:
    boundary, sounds, gap = match.groups()
    rest = match.string[match.end():]
    if not rest or not rest[0].isalnum() or rest.startswith(_LEXICAL):
        return match.group()
    if "呃" in sounds:
        return boundary
    if ("嗯" in sounds and boundary in ("？", "?")) or _ANSWER.match(rest):
        return match.group()
    if "啊" in sounds:
        # Stray 啊 attached directly to a fresh clause, not an exclamation.
        if sounds == "啊" and not gap and not re.match(r"[^，,。！？!?\n]{1,12}[！!]", rest):
            if rest.startswith(("我想", "我们", "我打算", "我准备", "这个", "这是", "接下来", "然后")):
                return boundary
    elif gap or rest.startswith(("我", "你", "他", "她", "这", "那", "下", "明", "今", "和", "接下来", "然后")):
        return boundary
    return match.group()


def _enumeration(match: re.Match) -> str:
    # Require a list delimiter or an explicit enumeration ending. Phrases
    # like 快跑啊，快跑啊！ can also have repeated final particles.
    if "、" not in match.group() and not match.string.startswith(("等等", "之类", "这些"), match.end()):
        return match.group()
    return re.sub(r"啊[呃嗯]*[、，, ]*", "、", match.group()).rstrip("、")


def _false_starts(text: str) -> str:
    # Repetitive sentence-openers, not a question or a sequence of instructions.
    filler = r"([，,。])然后呢[，, ]+(?=我|你|他|她|其实|现在|可能|也许|比如|就是|大家)"
    if len(re.findall(filler, text)) >= 3:
        text = re.sub(filler, "。", text)
        text = re.sub(r"[，,。]然后(?=比如说|举个例子)", "。", text)
    # An ASR block can end mid-stutter. Require three starts, since e.g.
    # 被被子盖住 and 把把手拧紧 contain two perfectly legitimate occurrences.
    text = re.sub(r"([被把])(?:[，, ]*\1){2,}[，,。 ]*(?![，,。 被把])(?=[\u4e00-\u9fff])",
                  lambda m: m[1] * (2 if m[1] + text[m.end()] in ("被子", "把手") else 1), text)

    def repeated(match: re.Match) -> str:
        phrase = match[1]
        if re.search(rf"[{_CHINESE_DIGITS}不没未无勿别只才]|禁止|如果|除非|可能", phrase):
            return match.group()
        return phrase

    # Only collapse a verbatim restart in a grammatical frame. Keep emphasis,
    # coordination, changed objects and incomplete matches on either side.
    text = re.sub(r"(被[\u4e00-\u9fff]{2,4}?)(?:\1)+(?=[的了过着])", repeated, text)
    text = re.sub(r"([这那])些(?:\1个){2,}(?!\1个|周|月|季度|星期|学期|礼拜|时)"
                  r"(?=[\u4e00-\u9fff])", r"\1些", text)
    text = re.sub(r"(^|[，,。！？!?\s]|其实|原来|发现|觉得|知道|但是|所以)已[，, ]*"
                  r"(?=(?:自己|[我你他她它]们?|大家)已经)", r"\1", text)
    return text


def _hesitations(text: str) -> str:
    """Only unambiguous fillers and false starts eligible for automatic insertion."""
    text = _false_starts(text)
    text = _RESTART.sub(r"\g<phrase>", text)
    text = re.sub(rf"({_VERB})\1+(?=(?:成|为|出){_CLASSIFIER})", r"\1", text)
    text = _ITEMS.sub(_enumeration, text)
    text = re.sub(r"(^|[，,。])(?:[嗯呃啊][，, ]*){2,}"
                  r"(?=我想|我打算|我们准备|那我们|这个问题|然后|接下来)", r"\1", text)
    text = re.sub(r"(^|[，,。！？!?\s])([嗯呃啊]+)([，,、 ]*)", _opening, text)
    # A trailing confirmation after an English name. Leave bare 对, counts
    # such as 五对 and compound words such as 核对 untouched.
    text = _FINAL_ACK.sub("。对。", text)
    text = re.sub(r"(?<=[^\W_啊嗯呃说写叫读是])[，, ]*[啊嗯]*呃[嗯呃]*(?=[。；\n]|$)", "", text)
    text = re.sub(r"(?<=[^\W_啊嗯呃不没未别])(?:啊呃+|呃[啊嗯]+|嗯呃+)"
                  r"(?![啊呃嗯逆哼字]|这个字)(?=[\u4e00-\u9fff])", "", text)
    text = re.sub(rf"({_CLASSIFIER})[啊嗯]*呃[嗯呃]*(?![呃嗯]|逆|字|这个字|哼)(?=\w)", r"\1", text)
    text = re.sub(r"(然后呢?|还有呢?|所以呢?|但是|其实|就是)[，, ]*[呃嗯]+[，, ]*(?![呃嗯]|逆|哼)(?=\w)",
                  r"\1，", text)
    # A stranded 去 before an abstract subject, not a destination or action.
    text = re.sub(rf"({_TRANSITION})[。，, ]*去[，, ]*(?={_SUBJECT})", r"\1，", text)
    # Mid-sentence, adjacent pronouns can be an object and then a subject.
    text = re.sub(r"(^|[，,。！？!?\s])(我们|你们|我|你)\2+(?!\2)(?=\w)", r"\1\2", text)
    text = re.sub(r"(这个|那个)(?:\1)+(?=\w)", r"\1", text)
    return re.sub(r"(我觉得|我们?打算|我们?准备|然后|就是|比如说|也就是说|接下来)"
                  r"(?:[，, ]*[啊呃嗯]*[，, ]*\1)+(?![，, ]*\1)(?=[，, ]*\w)", r"\1", text)


_ARMOR_PAIR = re.compile(
    r"(?:工资|公字|公鸡)(?P<join>[啊呀]?[ 、，,]*(?:和|与|跟|以及)|[啊呀]? *[、，,])"
    r"[ ]*护甲(?:[呀啊](?=等|[，。！]|$))?"
)
_ATTRIBUTE_CUE = re.compile(
    r"(?:围绕着?|(?:核心|属性|数值|加成|机制)(?:就|主要|分别)?(?:是|为|有|包括)|主打|侧重)[，, ]*$"
)


def _combat_terms(text: str) -> str:
    """A confirmed pair of combat stats, never a general homophone replacement."""
    def resolve(match: re.Match) -> str:
        context = text[max(0, match.start() - 48):match.start()]
        left = re.split(r"[。！？!?；;\n\ufffc]", context)[-1]
        # A recognizer break can separate a class from its pronoun. Only
        # bridge an adjacent statement explicitly describing that build.
        if re.fullmatch(r"\s*[他她它](?:的)?整体(?:上)?(?:应该)?(?:还是|主要)?围绕着?", left):
            previous, stop, _ = context.rpartition("。")
            if stop:
                left = re.split(r"[。！？!?；;\n\ufffc]", previous)[-1] + left
        if not (_ATTRIBUTE_CUE.search(left) and re.search(r"战士|卡牌|战斗", left)):
            return match.group()
        if re.search(r"发放|薪|待遇|元钱|雇佣|报酬|养殖|宠物|动物|原话|原文|写成|打错|错字|识别|[\x60“「]", left):
            return match.group()
        if re.match(r"的?(?:补贴|津贴|预算|成本|单价|发放|费用|采购|价格)", text[match.end():]):
            return match.group()
        join = match.group("join")
        return "攻击" + ("和" if join.startswith(("啊", "呀")) else join) + "护甲"

    return _ARMOR_PAIR.sub(resolve, text)


def _dictation_words(text: str) -> str:
    # Reuse this exact allowlist when deciding whether auto-paste is permitted.
    # Overlap of 大家 and 大众 in a possessive. Never change 大家众筹,
    # names, or free-standing mentions of either noun.
    text = re.sub(r"(影响|调动|带动|牵动|触动|打动|引起|引发|激起|激发|吸引|唤起)大家众"
                  r"(?=的(?:情绪|感情|感受|注意|兴趣|好奇|共鸣|热情|积极性))", r"\1大家", text)
    return _hesitations(_combat_terms(text))


def _clean_words(text: str) -> str:
    clean = _dictation_words(text.strip())
    clean = re.sub(r"(^|[，,。！？\s])(?:额+|就是说)[，,、 ]+(?=\S)", r"\1", clean)
    clean = _SCOPE.sub(lambda m: m.group() if _protected(m) else "", clean)
    clean = re.sub(r"(?<=[\u4e00-\u9fff])(?<!你)(?<!您)先别动(?=[，,。！!?？]|$)", "先不动", clean)
    for _ in range(3):
        changed = _CHANGE.sub(_correct_value, clean)
        if changed == clean:
            break
        clean = changed
    return clean.strip() or text.strip()


_NEGATIVES = ("不", "不要", "不用", "不是", "不能", "不行", "不许", "不可以", "别", "没", "没有", "未", "勿", "禁止")
_TOPIC = ("另外", "除此之外", "接下来", "至于", "再说说", "还有一点", "还有一件", "换个话题", "另一方面")
_NEW_CLAUSE = _TOPIC + ("后来", "比如说", "举个例子", "如果", "假如", "虽然", "即使", "哪怕")
_ORDINAL = re.compile(r"(?:然后|再说|接着说)?第[二三四五六七八九十2-9][只个件点条项组部分种位]")
_DEPENDENT = ("即使", "就算", "哪怕", "虽然", "尽管", "如果", "假如", "要是", "只要", "不管", "无论", "既然", "因为")
_CONTINUATION = ("仍然", "依然", "依旧", "还是", "照样", "也", "却", "但", "那就", "就会", "都", "所以")
_PAIR = re.compile(r"((?:" + "|".join(_DEPENDENT) + r")[^。！？!?；\n]{1,40})。"
                   r"(?=(?:[我你他她它]们?|大家)?(?:" + "|".join(_CONTINUATION)
                   + r"|就(?:不|先|要|能|去|可以|别|再|等|应该)))")
_DURATION_UNIT = r"(?:年|个月|天|小时|分钟|秒)"
_DURATIONS = re.compile(rf"(?<![\d.负+\-])({_NUMBER})({_DURATION_UNIT})(?=({_NUMBER})\2(?!级|代|纪|度))")
_INTRO_END = re.compile(r"(?:这样|这么)(?:想|做|安排|打算|考虑|设计|计划)?的?$")
_LIST_ACTION = re.compile(
    r"((?:[\w·]{1,12}、){2,}[\w·]{1,12}(?:等等?|之类)(?:的[\u4e00-\u9fff]{1,6}?)?)"
    r"(?=(?:去|再|然后|接着|一起|统一)?把|用来|拿来)"
)
_END = re.compile(r"([。！？!?]+[”」』）]?|\n+)")
_UNWANTED = ("<|", "<think", "</think", "\ufffd", "\x00")


def _sentences(match: re.Match) -> str:
    """Break a chain of clauses only at existing pauses, leaving lists alone."""
    clauses = match.group().split("，")
    if len(clauses) < 4 and len(match.group()) < 45:
        return match.group()
    result = clauses[0]
    size = len(result)
    for left, right in zip(clauses, clauses[1:]):
        introduction = (size >= 14 and len(right) >= 15 and _INTRO_END.search(left)
                        and right.startswith(("就是", "也就是", "具体", "比如", "我", "接下来")))
        new_topic = (len(clauses) >= 4 and size >= 20 and len(left) >= 5 and len(right) >= 5
                     and (right.startswith(_NEW_CLAUSE) or size >= 32 and right.startswith(
                         ("我", "他", "她", "它", "你", "大家", "这次", "今天", "明天", "现在", "不过", "但是",
                          "就算"))))
        if ((introduction or new_topic) and not left.startswith(_DEPENDENT) and not left.endswith(_NEGATIVES)):
            result += "。"
            size = 0
        else:
            result += "，"
        result += right
        size += len(right) + 1
    return result


def _layout(text: str) -> str:
    # Reapply these pauses after model punctuation as well as in fallback.
    # A list of possible durations, never guess a range or a correction.
    text = _DURATIONS.sub(lambda m: m[0] if m[1] == m[3] else m[0] + "、", text)
    text = re.sub(r"(^|[，,。！？!?\n]|然后)(比如说(?!话|明|服|唱|法)|也就是说|举个例子)"
                  r"。?(?=[\u4e00-\u9fff\d][^，,。！？!?\n]{4})", r"\1\2，", text)
    # Stand-alone connectors stranded by an audio cut belong to the next clause.
    text = re.sub(r"(^|[，,。！？!?\n])(但是|不过|所以|而且|然后|因为|如果|虽然|只要)。(?=\w)", r"\1\2", text)
    text = re.sub(r"(说|讲|读|念|写|看|听|试|做|走|跑)了一。(?=[次遍回句段声通趟篇下圈])", r"\1了一", text)
    text = _LIST_ACTION.sub(r"\1，", text)
    text = re.sub(rf"({_TRANSITION})(?=\w)", r"\1，", text)
    text = re.sub(rf"({_TRANSITION})。(?=\w)", r"\1，", text)
    text = re.sub(r"呢(?=主要是|就是|包括|来自)", "呢，", text)
    text = re.sub(r"然后(?=整体来说|总的来说)", "然后，", text)
    text = re.sub(r"(整体来说|总的来说)。?(?=\w)", r"\1，", text)
    text = re.sub(rf"(?<=[^。！？!?\n]{{14}})[，,](?={_TRANSITION}，{_SUBJECT}|然后，(?:整体来说|总的来说))",
                  "。", text)
    text = re.sub(r"(^|[。！？\n])(OK|ok)(?=我|这|那|接下来)", r"\1\2，", text)
    # Very short fragments behind a degree adverb, a possessive or a duration.
    text = re.sub(r"((?:比较|非常|特别|相当|格外)的|(?:回到|跑到|走进|放在|拿起|带上)自己的)"
                  r"[。，](?=[\u4e00-\u9fff])", r"\1", text)
    text = re.sub(rf"(这里|那里|这边|那边|已经|住了|等了|过了|[到来在去住][^，。！？\n]{{1,8}}[里内])。"
                  rf"(?={_NUMBER}(?:个?月|年|天|小时)(?:多|了))",
                  r"\1", text)
    # Paired clauses of a single thought, e.g. 虽然下雨了。但是我们仍然出发了。
    text = _PAIR.sub(r"\1，", text)
    text = re.sub(rf"({_NUMBER}{_DURATION_UNIT})。(?=(?:[我你他她它]们?|大家)就(?:可以|能|会))", r"\1，", text)
    text = re.sub(r"[^。！？!?\n]+", _sentences, text)
    if len(text) < 75:
        return text
    # Fall back to full sentence boundaries if the model supplied no paragraphs.
    parts = _END.split(text)
    size = 0
    remaining = len(text)
    for i in range(1, len(parts), 2):
        length = len(parts[i - 1]) + len(parts[i])
        size += length
        remaining -= length
        if "\n" in parts[i]:
            size = 0
        elif parts[i + 1] and remaining >= 28 and (
            size >= 140 or size >= 45 and
            (parts[i + 1].startswith(_TOPIC) or _ORDINAL.match(parts[i + 1]))
        ):
            parts[i] += "\n"
            size = 0
    return "".join(parts)


def basic_cleanup(text: str) -> str:
    """Conservative cleanup, also used when inference or validation fails."""
    return _preserve_quotes(text, lambda s: _layout(_clean_words(s)))


_LINE_BREAK = re.compile(r"[\r\n\u0085\u2028\u2029]+")


def dictation_paste_text(source: str, draft: str) -> str:
    """Keep a spoken paragraph inline, without changing the displayed draft."""
    if not _LINE_BREAK.search(draft) or _LINE_BREAK.search(source):
        # An explicitly multiline source already has its own layout.
        return draft
    parts = []
    for line in _LINE_BREAK.split(draft):
        line = line.strip(" \t\u3000")
        if not line:
            continue
        # Chinese sentences join directly. Preserve the word boundary in
        # "New\nYork", "10\n20" and English sentences separated by a break.
        if parts:
            left, right = parts[-1][-1], line[0]
            if ((left.isalnum() or left in ".,!?;:%)]\"'") and right.isalnum()
                    and east_asian_width(left) not in ("W", "F")
                    and east_asian_width(right) not in ("W", "F")):
                parts.append(" ")
        parts.append(line)
    return "".join(parts)


def _safe(source: str, result: str, *, punctuation_only: bool = False) -> bool:
    """Reject likely answers, fabrications and dropped constraints."""
    if not result or len(result) > len(source) * 1.4 + 4:
        return False
    if any(marker in result for marker in _UNWANTED):
        return False
    if _LITERAL.findall(source) != _LITERAL.findall(result):
        return False
    if result.startswith(("好的，", "当然", "以下是", "整理后", "校对后", "抱歉")) and not source.startswith(result[:2]):
        return False
    # Keep identifiers, including hyphenated model names, and numbers in order.
    tokens = (rf"[A-Za-z](?:[A-Za-z0-9_+-]|\.(?=\w))*|百分之{_NUMBER}|"
              rf"[-+负]?{_NUMBER}(?:%|元|美元|人民币|点半?|号|日|月|年|分钟|小时|天|次|人|份|页)?")

    def identifiers(text: str) -> list[str]:
        return re.findall(tokens, re.sub(r"一下|一点儿", "", text))

    if identifiers(source) != identifiers(result):
        return False

    # Similarity scores or negation counts can miss a changed recipient, date,
    # or a moved 不. Keep all content in order except narrow wording variants.
    def wording(text: str) -> str:
        if not punctuation_only:
            text = re.sub(r"还没(?:有)?(?:确)?定|(?:尚|暂)?未(?:确)?定|待定", "未定", text)
            text = re.sub(r"(?:别|不要)(?:写成|说成)(?:已经|已)选(?:定)?了", "尚未选定", text)
            text = re.sub(r"(?:尚|暂)未选定(?:方案)?", "尚未选定", text)

        # Keep internal pauses that can reverse intent, e.g. 不，要发 / 不要发.
        def pause(match: re.Match) -> str:
            if match.start() and match.end() < len(text):
                if text.endswith(_NEGATIVES, 0, match.start()):
                    return "," if match.group().strip() else ""
                if text[match.start() - 1].isnumeric() and text[match.end()].isnumeric():
                    return match.group()
            return ""

        return re.sub(r"[ \n,，。；、;]+", pause, text)

    return wording(source) == wording(result)


def automatic_safe(source: str, draft: str) -> bool:
    """Allow formatting, clear hesitations and confirmed terminology only."""
    if _safe(source, draft, punctuation_only=True):
        return True
    clean = _preserve_quotes(source, _dictation_words)
    return clean != source and _safe(clean, draft, punctuation_only=True)


def _punctuation_input(text: str) -> str:
    # SenseVoice often puts full stops at audio chunk boundaries. Giving those
    # to the model verbatim makes it copy them. Preserve sensitive pauses.
    text = _PAIR.sub(r"\1，", text)

    def keep(match: re.Match) -> str:
        if match[0] == "。" and text.startswith(_NEW_CLAUSE, match.end()):
            return "。"
        if match[0] == "，" and re.search(rf"[\d{_CHINESE_DIGITS}]{_DURATION_UNIT}$", text[:match.start()]):
            return "，"
        if re.match(r"(?:[我你他她它]们?|大家)就(?:先|会|不|能|可以|别|再)", text[match.end():]):
            return match[0]
        if text.endswith(_NEGATIVES, 0, match.start()):
            return match.group()
        if text[match.start() - 1].isnumeric() and text[match.end()].isnumeric():
            return match.group()
        return ""

    return re.sub(r"(?<=[\u4e00-\u9fff])[。，](?=[\u4e00-\u9fff])", keep, text)


def _aligned_punctuation(source: str, candidate: str) -> str:
    """Borrow only punctuation *inside* long verbatim spans, never new words."""
    if candidate.startswith("「") and candidate.endswith("」") and not source.startswith("「"):
        candidate = candidate[1:-1].strip()
    if not candidate or len(candidate) > 1.4 * len(source) + 4:
        return ""
    if any(marker in candidate for marker in _UNWANTED):
        return ""
    if _safe(source, candidate, punctuation_only=True):
        return candidate
    # Odd indices are individual characters, even indices are the gaps between
    # them. Questions, exclamations, quotes, decimals and symbols stay literal.
    original = re.split(r"([^，,。；;、 \n])", source)
    proposed = re.split(r"([^，,。；;、 \n])", candidate)
    letters = "".join(original[1::2])
    alignment = SequenceMatcher(None, letters, "".join(proposed[1::2]), autojunk=False)
    if alignment.ratio() < 0.90:
        return ""
    for start, other, count in alignment.get_matching_blocks():
        if count < 6:
            continue
        for offset in range(1, count):
            pos = start + offset
            gap = proposed[2 * (other + offset)]
            if gap == original[2 * pos] or not re.fullmatch(r"[，,。；;、]?\n{0,2}", gap):
                continue
            if letters.endswith(_NEGATIVES, 0, pos):
                continue
            left, right = letters[pos - 1:pos + 1]
            if (left.isnumeric() and right.isnumeric()) or (left.isascii() and right.isascii()):
                continue
            original[2 * pos] = gap
    result = "".join(original)
    return result if result != source and _safe(source, result, punctuation_only=True) else ""


def _blocks(text: str):
    """Limit the impact of a rejected generation without cutting up a phrase."""
    while len(text) > 320:
        stops = list(_END.finditer(text, 160, 300))
        if not stops:
            break
        end = stops[-1].end()
        yield text[:end]
        text = text[end:]
    yield text


def _bind_lifetime(process: subprocess.Popen) -> int:
    """Windows x64 job. Kernel terminates the child even on parent crash."""
    from ctypes import wintypes

    class Limits(ctypes.Structure):
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION (winnt.h).
        _fields_ = [
            ("times", ctypes.c_int64 * 2),
            ("flags", wintypes.DWORD),
            ("working_sets", ctypes.c_size_t * 2),
            ("active", wintypes.DWORD),
            ("affinity", ctypes.c_size_t),
            ("priority", wintypes.DWORD * 2),
            ("io", ctypes.c_uint64 * 6),
            ("memory", ctypes.c_size_t * 4),
        ]

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateJobObjectW.restype = wintypes.HANDLE
    job = api.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = Limits(flags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    handle = wintypes.HANDLE(job)
    if not api.SetInformationJobObject(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)) or not (
        api.AssignProcessToJobObject(handle, wintypes.HANDLE(int(process._handle)))
    ):
        error = ctypes.WinError(ctypes.get_last_error())
        api.CloseHandle(handle)
        raise error
    return job


_FAILURES = (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, IndexError)


class Writer:
    """Construct and call on a worker thread. Call close on application exit."""

    def __init__(self, model_dir: Path, stop_event: threading.Event | None = None):
        self._child = None
        self._job = None
        self._ready = False
        self.used_ai = False
        directory = Path(model_dir).resolve()
        server = directory / "llama" / "llama-server.exe"
        model = directory / MODEL
        if os.name != "nt" or (stop_event and stop_event.is_set()):
            return
        if not (server.is_file() and model.is_file()):
            return
        self._key = secrets.token_hex(32)
        self._alias = secrets.token_hex(16)
        try:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                self._port = sock.getsockname()[1]
            # Avoid inheriting any llama logging, remote model or cache settings.
            env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("LLAMA_", "GGML_"))}
            env["LLAMA_API_KEY"] = self._key
            self._child = subprocess.Popen(
                [server, "-m", model, "--host", "127.0.0.1", "--port", str(self._port),
                 "--offline", "--log-disable", "--no-webui", "--no-cache-prompt",
                 "--no-slots", "--cache-ram", "0", "--reasoning", "off",
                 "--parallel", "1", "--threads", "6", "--ctx-size", "4096",
                 "--device", "Vulkan0", "--n-gpu-layers", "99", "--alias", self._alias],
                env=env, cwd=server.parent, creationflags=subprocess.CREATE_NO_WINDOW,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self._job = _bind_lifetime(self._child)
            self._ready = self._warmup(stop_event or threading.Event())
        except _FAILURES:
            pass
        finally:
            if not self._ready:
                self.close()

    def _warmup(self, stop: threading.Event) -> bool:
        deadline = time.monotonic() + 24
        while self._child.poll() is None and time.monotonic() < deadline and not stop.is_set():
            try:
                if self._request("/v1/models", timeout=0.4)["data"][0]["id"] != self._alias:
                    return False
            except (OSError, http.client.HTTPException):
                stop.wait(0.1)
                continue

            # The first Vulkan request may block while pipelines compile. Killing
            # this child closes its socket and unblocks the waiting HTTP call.
            finished = threading.Event()

            def cancel_if_stopping(child: subprocess.Popen) -> None:
                while not finished.wait(0.05):
                    if stop.is_set():
                        try:
                            child.kill()
                        except OSError:
                            pass
                        return

            watcher = threading.Thread(target=cancel_if_stopping, args=(self._child,), daemon=True)
            watcher.start()
            try:
                return bool(self._generate("今天好。", timeout=15)) and not stop.is_set()
            finally:
                finished.set()
                watcher.join(timeout=0.2)
        return False

    @property
    def available(self) -> bool:
        child = self._child
        return self._ready and child is not None and child.poll() is None

    def _request(self, path: str, data=None, timeout: float = 10) -> dict:
        # Direct loopback socket. No proxy, redirects, files or request logging.
        conn = http.client.HTTPConnection("127.0.0.1", self._port, timeout=timeout)
        try:
            body = None if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8")
            conn.request("GET" if body is None else "POST", path, body,
                         {"Authorization": "Bearer " + self._key, "Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise OSError("Local editor unavailable")
            return json.loads(response.read(128 * 1024))
        finally:
            conn.close()

    def _generate(self, text: str, timeout: float = 10, system: str = _SYSTEM,
                  *, max_tokens: int | None = None, think: bool = False) -> str:
        request = {
            "model": self._alias,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": "「" + text + "」"}],
            "temperature": 0,
            "max_tokens": max_tokens if max_tokens is not None else min(1600, len(text) * 2 + 64),
        }
        if think:
            # Override the low-latency dictation preset for explicit F8 tasks.
            # Only use the final answer, never display or cache a reasoning trace.
            request.update(chat_template_kwargs={"enable_thinking": True}, reasoning_budget=750)
        response = self._request("/v1/chat/completions", request, timeout)
        choice = response["choices"][0]
        if choice["finish_reason"] != "stop":
            return ""
        content = choice["message"]["content"]
        return content.strip() if isinstance(content, str) else ""

    def preview(self, text: str) -> str:
        """An explicit rewrite for review only. Never eligible for automatic insertion."""
        if not self.available or not text.strip() or len(text) > 1100 or "<|" in text:
            return ""
        try:
            result = self._generate(text, system=_PROSE)
        except _FAILURES:
            self.close()
            return ""
        if (not result or len(result) > 1.25 * len(text) + 6
                or any(t in result for t in ("<|", "<think", "</think", "\x00"))
                or result.startswith(("当然可以", "好的，", "以下是", "精简后", "抱歉"))):
            return ""
        terms = r"[A-Za-z][A-Za-z0-9_+-]*|[+负-]?\d+(?:\.\d+)?(?:[%％]|万元|元|美元|人|点半?)?|今天|明天|后天|昨天|[周][一二三四五六日天]"
        if re.findall(terms, result) != re.findall(terms, text):
            return ""
        for marker in (r"没|不|未|否|暂缓|别|勿|禁止", r"可能|也许|考虑|预计|或许|大概|待定"):
            if re.search(marker, text) and not re.search(marker, result):
                return ""
        return result

    def rewrite(self, text: str) -> str:
        self.used_ai = False
        clean = _preserve_quotes(text, _clean_words)
        if not self.available or not clean or len(clean) > 1100 or "<|" in clean:
            return _preserve_quotes(clean, _layout)
        # Keep the editor's short-form correction mode for concise notes.
        punctuate = len(clean) >= 55 or clean.count("。") >= 4 or clean.count("，") >= 4
        deadline = time.monotonic() + 10
        parts = []
        for block in _blocks(clean):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self.available:
                parts.append(block)
                continue
            try:
                if punctuate:
                    candidate = self._generate(_punctuation_input(block), timeout=remaining, system=_PUNCTUATE)
                    candidate = _aligned_punctuation(block, candidate)
                else:
                    candidate = self._generate(block)
                    if not _safe(block, candidate):
                        candidate = ""
            except _FAILURES:
                self.close()
                candidate = ""
            self.used_ai |= bool(candidate)
            parts.append(candidate or block)
        result = "".join(parts)
        if _FINAL_ACK.search(text.strip()):
            # A punctuation pass may have joined the confirmation back on.
            result = re.sub(r"(?<=[A-Za-z])[，,。 \n]*对。?$", "。对。", result)
        return _preserve_quotes(result, _layout)

    def close(self) -> None:
        self._ready = False
        job, self._job = self._job, None
        if job:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(job))
        child, self._child = self._child, None
        if child is not None:
            try:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
