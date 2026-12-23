"""Plain XML saves — .NET serializer output, Unity/Godot XML, and similar.

Read with the standard library's parser, which does not resolve external
entities, so a save cannot talk this into fetching anything. Values live in
element text and attributes; structure is carried through untouched.

Written back as the text that was read, with only the changed values put in
their places (_spans_of): the parser's own writer would give the same data in
another dress - line ends turned to LF, comments and unused namespace
declarations gone, quotes and empty tags its way. That writer is kept for the
document whose text cannot be followed to the letter.
"""
import re
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as _escape

# One piece of markup: a comment, a processing instruction, a CDATA section, a document type, an end tag, or a
# start tag with its attributes (a ">" inside a quoted value does not end it).
_MARKUP = re.compile(
    r"<!--.*?-->|<\?.*?\?>|<!\[CDATA\[.*?\]\]>|<!DOCTYPE(?:[^<>\[\]]|\[.*?\])*>"
    r"|</\s*([^\s>]+)\s*>"
    r"|<([^\s/>!?][^\s/>]*)((?:\s+[^\s=/>]+\s*=\s*(?:\"[^\"]*\"|'[^']*'))*)\s*(/?)>", re.S)
_ASIDE = re.compile(r"<!--.*?-->|<\?.*?\?>", re.S)
_CDATA = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.S)
_ATTRIBUTE = re.compile(r"([^\s=/>]+)\s*=\s*(\"[^\"]*\"|'[^']*')", re.S)
_ENTITY = re.compile(r"&(#x[0-9a-fA-F]+|#[0-9]+|[A-Za-z][\w.-]*);")
_NAMED = {"lt": "<", "gt": ">", "amp": "&", "quot": '"', "apos": "'"}


def _plain(raw: str) -> str:
    """*raw* as the parser reads it: entities resolved, line ends as LF. ValueError for an entity not of XML's."""
    if "\r" in raw:
        raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    if "&" not in raw:
        return raw

    def one(m):
        name = m.group(1)
        if name[0] == "#":
            return chr(int(name[2:], 16) if name[1] in "xX" else int(name[1:]))
        return _NAMED[name]                       # (KeyError is a ValueError's cousin: caught as one below)
    try:
        return _ENTITY.sub(one, raw)
    except KeyError as e:
        raise ValueError(f"entity {e}") from e


def _spans_of(text: str):
    """Where each value of *text* is written, in the order XmlDoc._gather lists them: [(start, end, quote)],
    quote being the attribute's own or "" for an element's text; None in place of a text that is not plain
    characters. None when the text cannot be followed."""
    spans = []
    stack = []                     # per open element: [where its content starts, whether it has a child or markup]
    pos = 0
    for m in _MARKUP.finditer(text):
        if "<" in text[pos:m.start()]:
            return None
        pos = m.end()
        closing, opening = m.group(1), m.group(2)
        if opening is not None:
            if stack:
                stack[-1][1] = True
            at = m.start(3)
            for a in _ATTRIBUTE.finditer(m.group(3)):
                name = a.group(1)
                if name == "xmlns" or name.startswith("xmlns:"):
                    continue                      # (a namespace declaration is not a value)
                spans.append((at + a.start(2) + 1, at + a.end(2) - 1, a.group(2)[0]))
            if not m.group(4):
                stack.append([m.end(), False])
        elif closing is not None:
            if not stack:
                return None
            start, has_child = stack.pop()
            raw = text[start:m.start()]
            if has_child:
                continue                          # (its own text is the file's layout, not a value)
            if "<" not in raw:
                if raw.strip():
                    lead = len(raw) - len(raw.lstrip())
                    spans.append((start + lead, start + len(raw.rstrip()), ""))
            elif _CDATA.sub(r"\1", _ASIDE.sub("", raw)).strip():
                # (a text with a comment or a CDATA section in it is a value, but not one run of characters
                # to write over)
                spans.append(None)
    if stack or "<" in text[pos:]:
        return None
    return spans


class XmlSaveError(ValueError):
    pass


def kind_of_text(text: str) -> str:
    """What a piece of text in a save is: a number, a flag, or words."""
    low = text.strip().lower()
    if low in ("true", "false"):
        return "bool"
    try:
        int(text)
        return "int"
    except ValueError:
        pass
    try:
        float(text)
        return "float"
    except ValueError:
        return "str"


def value_of_text(text: str):
    kind = kind_of_text(text)
    if kind == "bool":
        return text.strip().lower() == "true"
    if kind == "int":
        return int(text)
    if kind == "float":
        return float(text)
    return text


class XmlDoc:
    """One XML document opened for editing."""

    def __init__(self):
        self._tree = None
        self._spots = []          # (element, attribute name or None, where)
        self._declaration = b""
        self._encoding = "utf-8"
        # What the file has around its declaration, kept as it came: the UTF-8 mark before it (.NET writes
        # one), and the line break after it.
        self._mark = b""
        self._gap = b"\n"
        # The text that was read and where each value is in it (_spans_of), with the values as they were: None
        # when the text cannot be followed, and the parser's writer is used.
        self._text = None
        self._spans = None
        self._was = []

    def load(self, data: bytes) -> None:
        self._mark = b""
        self._text = self._spans = None
        if data.startswith(b"\xef\xbb\xbf"):
            self._mark = data[:3]
            data = data[3:]
        head = data[:200].lstrip()
        if head.startswith(b"<?xml"):
            end = data.find(b"?>")
            if end > 0:
                self._declaration = data[:end + 2]
                rest = data[end + 2:end + 202]
                self._gap = rest[:len(rest) - len(rest.lstrip())]
                match = re.search(rb'encoding=["\']([\w-]+)["\']',
                                  self._declaration)
                if match:
                    self._encoding = match.group(1).decode("ascii", "ignore")
        try:
            self._tree = ET.fromstring(data.decode(self._encoding, "replace"))
        except ET.ParseError as e:
            raise XmlSaveError(f"this XML will not parse: {e}") from e
        self._spots = []
        self._gather(self._tree, "")
        if not self._spots:
            raise XmlSaveError("this XML holds no values to edit")
        self._follow(data)

    def _now(self) -> list:
        return [node.attrib[attr] if attr else (node.text or "").strip() for node, attr, _where in self._spots]

    def _follow(self, data: bytes) -> None:
        """Keep the text and each value's place in it - only when every place found holds the very value the
        parser read, in the same order, and the text is the file's bytes exactly."""
        try:
            text = data.decode(self._encoding)
            if text.encode(self._encoding) != data:
                return
            spans = _spans_of(text)
            was = self._now()
            if spans is None or len(spans) != len(was):
                return
            for span, value, (_node, attr, _where) in zip(spans, was, self._spots):
                if span is None:
                    continue
                raw = _plain(text[span[0]:span[1]])
                if attr:                          # (the parser turns a tab or a line end in an attribute to a space)
                    raw = raw.replace("\n", " ").replace("\t", " ")
                if (raw if attr else raw.strip()) != value or bool(attr) != bool(span[2]):
                    return
        except (ValueError, LookupError):
            return
        self._text, self._spans, self._was = text, spans, was

    def _gather(self, node, prefix: str) -> None:
        where = f"{prefix}/{node.tag}" if prefix else str(node.tag)
        for name in node.attrib:
            self._spots.append((node, name, where))
        children = list(node)
        text = (node.text or "").strip()
        # An element with children has no value of its own: whatever sits
        # between its tags is the layout of the file, not a value anybody set.
        if text and not children:
            self._spots.append((node, None, where))
        for child in children:
            self._gather(child, where)

    def _exact(self) -> "bytes | None":
        """The text read, with each changed value written in its place; None when that cannot be done."""
        if self._spans is None:
            return None
        now = self._now()
        if len(now) != len(self._was):
            return None
        text = self._text
        out = []
        pos = 0
        for i, value in enumerate(now):
            if value == self._was[i]:
                continue
            span = self._spans[i]
            if span is None:
                return None
            start, end, quote = span
            out.append(text[pos:start])
            out.append(_escape(value, {quote: "&quot;" if quote == '"' else "&apos;"}) if quote else _escape(value))
            pos = end
        if not out:
            return self._mark + text.encode(self._encoding)
        out.append(text[pos:])
        try:
            return self._mark + "".join(out).encode(self._encoding)
        except UnicodeEncodeError:
            return None

    def dump(self) -> bytes:
        exact = self._exact()
        if exact is not None:
            return exact
        body = ET.tostring(self._tree, encoding="unicode")
        raw = body.encode(self._encoding, "xmlcharrefreplace")
        if self._declaration:
            return self._mark + self._declaration + self._gap + raw
        return self._mark + raw

    def values(self) -> list:
        """(index, label, kind, value, group) for every editable spot."""
        out = []
        for i, (node, attr, where) in enumerate(self._spots):
            text = node.attrib[attr] if attr else (node.text or "").strip()
            label = f"{node.tag}@{attr}" if attr else str(node.tag)
            group = where.rsplit("/", 1)[0] if "/" in where else "(root)"
            out.append((i, label, kind_of_text(text), value_of_text(text),
                        group))
        return out

    def set_value(self, index: int, value) -> None:
        node, attr, _where = self._spots[index]
        text = "true" if value is True else "false" if value is False \
            else str(value)
        if attr:
            node.attrib[attr] = text
        else:
            node.text = text


def loads(data: bytes) -> XmlDoc:
    doc = XmlDoc()
    doc.load(data)
    return doc
