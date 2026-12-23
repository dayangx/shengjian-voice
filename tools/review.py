"""用虚构样例检查文字中的关键信息，无需模型或系统权限。"""

import argparse
from pathlib import Path
import re
import tomllib
from unicodedata import normalize


def cases():
    path = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "dictation.toml"
    with path.open("rb") as data:
        return tomllib.load(data)


def contains(text, phrase):
    expression = re.escape(normalize("NFKC", phrase).casefold())
    # “110%”不应匹配“10%”，“15%”也不应触发旧值“5%”。
    if phrase[0].isdigit():
        expression = r"(?<![\d.])" + expression
    return bool(re.search(expression, text))


def review(case, candidate):
    text = normalize("NFKC", candidate).casefold()
    missing = [" / ".join(group) for group in case["required"]
               if not any(contains(text, phrase) for phrase in group)]
    unexpected = [phrase for phrase in case["forbidden"] if contains(text, phrase)]
    return missing, unexpected


def main():
    options = cases()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=options)
    case = options[parser.parse_args().case]
    print("模拟口述\n" + case["spoken"])
    candidate = input("请输入一行候选成稿\n")
    missing, unexpected = review(case, candidate)
    if missing:
        print("请核对是否缺少", "、".join(missing))
    if unexpected:
        print("请核对是否误写", "、".join(unexpected))
    if not missing and not unexpected:
        print("关键字检查未发现异常，仍需人工核对语义。")
    print("参考表达\n" + case["reference"])
    return int(bool(missing or unexpected))


if __name__ == "__main__":
    raise SystemExit(main())
