"""Where each value of a JSON text is written, so a save is rewritten as the very text it was.

``json.dumps`` writes a document in ITS style: a number with the digits it prefers (a game's ``0.10000000000000001``
comes back as ``0.1``, the same number), a string without the escapes it finds needless (``\\/``
becomes ``/``), and the spacing it was told. All of it is the same data - and none of it is the file the game
wrote. Kept here is where every value sits in the text that was read, so writing means: that text, with only the
values that were changed written anew in their places.

``Spans.of`` answers None for a text it cannot follow to the letter (each value it finds must be the one the real
parser read, in the same order), and ``Spans.text`` answers None once the document's shape is no longer the one
that was read (an entry added or removed): the caller then writes in a style, as it always did.
"""
import json
import re

# A string (its body may hold escaped quotes), a mark of structure, or a number / literal.
_TOKEN = re.compile(r'[ \t\r\n]*(?:"((?:[^"\\]|\\.)*)"|([{}\[\],:])|([-+0-9A-Za-z.]+))', re.S)
_INT = re.compile(r"-?[0-9]+\Z")
_LITERALS = {"true": True, "false": False, "null": None}


def _same(a, b) -> bool:
    if type(a) is not type(b):
        return False
    return a == b or (a != a and b != b)             # (NaN is itself here)


def _shape(node, shape: list, leaves: list) -> None:
    """The containers of *node* in order (a dict's keys, a list's length) and its values in order."""
    stack = [node]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            shape.append(tuple(node))
            stack.extend(reversed(node.values()))
        elif isinstance(node, list):
            shape.append(len(node))
            stack.extend(reversed(node))
        else:
            leaves.append(node)


class Spans:
    def __init__(self):
        self.text = ""
        self.spans = []            # (start, end) of each value, in the order _shape lists them
        self.shape = []
        self.leaves = []           # the values as they were read
        self.ascii_only = False
        self.slashes = False       # the text escapes "/" as "\/"

    @classmethod
    def of(cls, text: str, data) -> "Spans | None":
        """The places of *data*'s values in *text* (which json.loads read as *data*), or None."""
        shape, leaves = [], []
        try:
            _shape(data, shape, leaves)
        except RecursionError:
            return None
        spans = []
        stack = []                 # True per open object, False per open array
        key_next = False
        pos = 0
        count = len(leaves)
        n = 0
        for m in _TOKEN.finditer(text):
            if m.start() != pos:
                return None
            pos = m.end()
            mark = m.group(2)
            if mark is not None:
                if mark == "{":
                    stack.append(True)
                    key_next = True
                elif mark == "[":
                    stack.append(False)
                    key_next = False
                elif mark == ",":
                    key_next = bool(stack) and stack[-1]
                elif mark == ":":
                    key_next = False
                else:
                    if not stack:
                        return None
                    stack.pop()
                continue
            body = m.group(1)
            if body is not None:
                if key_next:
                    continue
                try:
                    value = body if "\\" not in body else json.loads(f'"{body}"')
                except ValueError:
                    return None
                start = m.end() - len(body) - 2
            else:
                word = m.group(3)
                start = m.end() - len(word)
                if word in _LITERALS:
                    value = _LITERALS[word]
                elif _INT.match(word):
                    value = int(word)
                else:
                    try:
                        value = float(word)
                    except ValueError:
                        return None
            if n >= count or not _same(value, leaves[n]):
                return None
            spans.append((start, m.end()))
            n += 1
        if n != count or stack or text[pos:].strip():
            return None
        self = cls()
        self.text, self.spans, self.shape, self.leaves = text, spans, shape, leaves
        self.ascii_only = text.isascii()
        self.slashes = "\\/" in text
        return self

    def rewrite(self, data) -> "str | None":
        """The text for *data*: the one read, with each changed value written in its place. None when *data* no
        longer has the shape that was read."""
        shape, leaves = [], []
        try:
            _shape(data, shape, leaves)
        except RecursionError:
            return None
        if shape != self.shape or len(leaves) != len(self.leaves):
            return None
        was = self.leaves
        changed = [i for i, value in enumerate(leaves) if value is not was[i] and not _same(value, was[i])]
        if not changed:
            return self.text
        text, spans = self.text, self.spans
        out = []
        pos = 0
        for i in changed:
            start, end = spans[i]
            try:
                new = json.dumps(leaves[i], ensure_ascii=self.ascii_only)
            except (TypeError, ValueError):
                return None
            if self.slashes and isinstance(leaves[i], str):
                new = new.replace("/", "\\/")
            out.append(text[pos:start])
            out.append(new)
            pos = end
        out.append(text[pos:])
        return "".join(out)
