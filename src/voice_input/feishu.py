"""A pinned, user-scoped Feishu document. Model output never supplies a destination."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import xml.etree.ElementTree as ET

# Pin the explicitly selected profile for the life of this process.
_PROFILE = os.environ.get("SHENGJIAN_LARK_PROFILE", "")
_ADDRESS = re.compile(r"https://(?:[a-zA-Z0-9-]+\.)+feishu\.cn/(wiki|docx)/([A-Za-z0-9]{15,48})")
_ID = re.compile(r"[A-Za-z0-9]{10,64}")
_UNCERTAIN = "未确认写入结果，请核对飞书。为避免重复，未重发。"


class DocumentError(ValueError):
    """Safe to display. Do not include document contents, CLI errors or credentials."""


def _cli(*args, body=None):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", _PROFILE):
        raise DocumentError("请先设置 SHENGJIAN_LARK_PROFILE 并重启声笺，或关闭「飞书直写」。")
    # Run the installed executable, never a shell. XML goes over stdin.
    exe = Path(os.environ["APPDATA"]) / "npm/node_modules/@larksuite/cli/bin/lark-cli.exe"
    env = dict(os.environ, LARKSUITE_CLI_NO_UPDATE_NOTIFIER="1", LARK_CLI_RUN="true",
               LARKSUITE_CLI_NO_SKILLS_NOTIFIER="1")
    try:
        proc = subprocess.run([str(exe), *args, "--as", "user", "--profile", _PROFILE],
                              input=(body or "").encode(), stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
                              env=env, timeout=16)
        result = json.loads(proc.stdout)
        if proc.returncode or not isinstance(result, dict) or result.get("ok") is False:
            raise ValueError()
        data = result.get("data", result)
        if not isinstance(data, dict):
            raise ValueError()
        return data
    except (OSError, ValueError, subprocess.SubprocessError):
        raise DocumentError("飞书请求未完成，请检查网络和个人账号授权。") from None


def _identity():
    who = _cli("whoami")
    if (who.get("identity") == "user" and who.get("profile") == _PROFILE
            and who.get("tokenStatus") == "ready" and who.get("onBehalfOf", {}).get("openId")):
        return who["onBehalfOf"]["openId"]
    raise DocumentError("请先连接飞书个人账号。")


def _owned(address, me):
    found = _ADDRESS.fullmatch(address)
    if not found:
        raise DocumentError("未确认飞书文档地址。")
    kind, key = found.groups()
    if kind == "wiki":
        node = _cli("wiki", "+node-get", "--node-token", key)
        if (node.get("node_token") == key and node.get("node_type") == "origin"
                and node.get("owner") == me and node.get("obj_type") == "docx"
                and _ID.fullmatch(node.get("obj_token", ""))):
            return node["obj_token"]
    else:
        query = {"request_docs": [{"doc_type": "docx", "doc_token": key}]}
        data = _cli("drive", "metas", "batch_query", "--data", json.dumps(query))
        if any(item.get("doc_token") == key and item.get("owner_id") == me
               and item.get("doc_type") == "docx" for item in data.get("metas", [])):
            return key
    raise DocumentError("仅可操作当前个人账号拥有的飞书文档。")


def text_of(e):
    return "".join(e.itertext())


def units(root):
    # The XML serializer groups successive list items under a wrapper with no id.
    for element in root:
        if element.tag in ("ul", "ol"):
            yield from element
        else:
            yield element


def parse(xml):
    try:
        if len(xml) > 4_000_000 or "<!" in xml:
            raise ValueError()
        return tuple(units(ET.fromstring("<doc>" + xml + "</doc>")))
    except (ET.ParseError, ValueError):
        raise DocumentError("文档结构暂时无法核对。") from None


def signature(element):
    value = re.sub(r"\s+", "", text_of(element))
    if element.tag == "table":
        value = tuple(tuple(re.sub(r"\s+", "", text_of(cell)) for cell in row)
                      for row in element.iter("tr"))
    return element.tag, value


@dataclass(frozen=True, repr=False)
class Document:
    key: str
    revision: int
    blocks: tuple

    def _snapshot(self):
        return tuple(ET.tostring(e, encoding="unicode") for e in self.blocks)

    def same(self, other):
        return (self.key == other.key and self.revision == other.revision
                and self._snapshot() == other._snapshot())

    def context(self, index, limit=2300):
        # Keep the nearest blocks and the current heading. Never send CLI XML or ids.
        def describe(e):
            raw = text_of(e)
            if e.tag == "table":
                raw = "\n".join(" | ".join(text_of(c) for c in row) for row in e.iter("tr"))
            return f"[{e.tag}] {raw[:900]}"
        section = next((describe(e) for e in reversed(self.blocks[1:index])
                        if e.tag in {"h1", "h2", "h3", "h4", "h5", "h6"}), "")
        before = "\n".join(map(describe, self.blocks[max(1, index-10):index]))
        after = "\n".join(map(describe, self.blocks[index:index+5]))
        return (describe(self.blocks[0])[:120] + "\n" + section[:120] + "\n" +
                before[-(limit*2//3):] + "\n【操作位置】\n" + after[:limit//3])


def _fetch(key):
    doc = _cli("docs", "+fetch", "--doc", key, "--detail", "full").get("document", {})
    if (doc.get("document_id") != key or not isinstance(doc.get("content"), str)
            or type(doc.get("revision_id")) is not int or doc["revision_id"] < 1 or doc.get("has_more")):
        raise DocumentError("未拿到完整的原文档，请检查权限。")
    blocks = parse(doc["content"])
    ids = {e.get("id", "") for e in blocks}
    if (not blocks or blocks[0].tag != "title" or blocks[0].get("id") != key
            or len(ids) != len(blocks) or not all(map(_ID.fullmatch, ids))):
        raise DocumentError("无法唯一核对文档中的段落。")
    return Document(key, doc["revision_id"], blocks)


@dataclass(frozen=True, repr=False)
class Edit:
    # insert before index or replace just one plain/replayable block
    index: int
    xml: str
    replace: bool = False


@dataclass(frozen=True, repr=False)
class Change:
    key: str
    revision: int
    index: int
    written: tuple[str, ...]
    previous: str

    def validate(self, doc):
        region = doc._snapshot()[self.index:self.index+len(self.written)]
        if doc.key != self.key or doc.revision != self.revision or region != self.written:
            raise DocumentError("原文档已变化，本次未操作。请在飞书核对。")


def replay_xml(e):
    """Only replay simple material, without ids, external entities or references."""
    if e.tag not in {"p", "table"}:
        raise DocumentError("这里只支持改写普通段落或刚生成的表格。")
    copy = ET.fromstring(ET.tostring(e))
    for item in copy.iter():
        if item.tag not in {"p", "table", "tbody", "thead", "tr", "td", "th", "b", "br", "colgroup", "col"}:
            raise DocumentError("此处含特殊格式，已保留原文。")
        item.attrib.pop("id", None)
        if any(name not in {"width", "background-color", "vertical-align", "align"}
               for name in item.attrib):
            raise DocumentError("此处含特殊样式，已保留原文。")
    return ET.tostring(copy, encoding="unicode", short_empty_elements=False)


@dataclass(frozen=True, repr=False)
class Session:
    address: str
    owner: str
    doc: Document

    @classmethod
    def open(cls, url):
        me = _identity()
        return cls(url, me, _fetch(_owned(url, me)))

    def reference(self, title):
        # Exact, explicitly spoken title only. A reference is returned as text, never as a Session.
        if _identity() != self.owner:
            raise DocumentError("个人账号发生变化，请重新开始。")
        if not 1 < len(title) <= 72 or not re.fullmatch(r"[\w ·.（）()\u3400-\u9fff-]+", title):
            raise DocumentError("请用完整的飞书文档标题指定参考资料。")
        results = _cli("docs", "+search", "--query", title, "--page-size", "20")
        candidates = {r.get("result_meta", {}).get("url", "") for r in results.get("results", [])
                      if re.sub(r"</?h>", "", r.get("title_highlighted", r.get("title_highlight", ""))) == title}
        if len(candidates) != 1 or results.get("has_more"):
            raise DocumentError("参考文档不唯一或没找到，请说出完整标题。")
        ref = _fetch(_owned(candidates.pop(), self.owner))
        if text_of(ref.blocks[0]) != title:
            raise DocumentError("参考标题有变化，本次未使用。")
        return "\n".join(text_of(e) for e in ref.blocks)[:1600]

    def _send(self, command, ids, xml, check):
        doc = self.doc
        if (_identity() != self.owner or _owned(self.address, self.owner) != doc.key
                or not doc.same(_fetch(doc.key))):
            raise DocumentError("编辑期间文档已变化，已停止，请核对后再试。")
        params = ["docs", "+update", "--doc", doc.key, "--revision-id", str(doc.revision),
                  "--command", command, "--block-id", ids]
        if xml:
            params += ["--content", "-"]
        # Arm only at dispatch, after any cancellable remote work.
        if not check():
            raise DocumentError("光标或窗口已变化。没有提交。")
        try:
            result = _cli(*params, body=xml)
            current = _fetch(doc.key)
        except Exception:
            raise DocumentError(_UNCERTAIN) from None
        if result.get("result") != "success" or current.revision <= doc.revision:
            raise DocumentError(_UNCERTAIN)
        return current

    def write(self, edit: Edit, check):
        i = edit.index
        doc = self.doc
        wanted = parse(edit.xml)
        if not 1 <= i <= len(doc.blocks) - int(edit.replace) or not 1 <= len(wanted) <= 80:
            raise DocumentError("写入范围不明确，已留稿。")
        previous = ""
        if edit.replace:
            if len(wanted) != 1 or wanted[0].tag != doc.blocks[i].tag:
                raise DocumentError("改写范围过大，请仅选择一个普通段落。")
            previous = replay_xml(doc.blocks[i])
            command, key = "block_replace", doc.blocks[i].get("id")
        else:
            command = "block_insert_after"
            key = doc.blocks[i-1].get("id") if i > 1 else "0"
        after = self._send(command, key, edit.xml, check)
        n = len(wanted)
        inserted = after.blocks[i:i+n]
        if (after._snapshot()[:i] != doc._snapshot()[:i]
                or after._snapshot()[i+n:] != doc._snapshot()[i+int(edit.replace):]
                or list(map(signature, inserted)) != list(map(signature, wanted))):
            raise DocumentError(_UNCERTAIN)
        return Change(doc.key, after.revision, i, after._snapshot()[i:i+n], previous)

    def undo(self, change: Change, check):
        doc = self.doc
        change.validate(doc)
        i, n = change.index, len(change.written)
        ids = ",".join(e.get("id") for e in doc.blocks[i:i+n])
        prev = change.previous
        new = self._send("block_replace" if prev else "block_delete", ids, prev, check)
        snap = new._snapshot()
        if (snap[:i] != doc._snapshot()[:i] or snap[i+bool(prev):] != doc._snapshot()[i+n:]
                or (prev and signature(new.blocks[i]) != signature(parse(prev)[0]))):
            raise DocumentError(_UNCERTAIN)
