"""A tolerant parser for TM1 rule files.

It does not evaluate rules. It splits a rule file into statements and pulls out what the checks need:
  * the statement's area and its N:, C: or S: prefix
  * every function call with its arguments, marking which arguments are plain string literals
  * every shorthand cell reference [...] on the right-hand side
  * for feeders, each target: a same-cube area or a DB(...) call

Anything it cannot read as a literal (an expression, !dim, a nested call, a string built with |) is kept as
dynamic, so the checks skip it rather than guess. Unparseable statements are returned with kind "unknown".
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

KEYWORDS = {"SKIPCHECK", "FEEDERS", "FEEDSTRINGS", "UNDEFVALS"}


@dataclass
class Token:
    kind: str   # STR, NAME, DIMREF, PUNCT
    value: str
    line: int
    pos: int
    end: int = 0


_PUNCT2 = ("=>", "<=", ">=", "<>", "@=", "@<", "@>")


def tokenize(text: str) -> list[Token]:
    toks: list[Token] = []
    i, n, line = 0, len(text), 1
    while i < n:
        ch = text[i]
        if ch == "\n":
            line += 1
            i += 1
        elif ch in " \t\r":
            i += 1
        elif ch == "#":
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "'":
            start, j, buf, start_line = i, i + 1, [], line
            while j < n:
                if text[j] == "'":
                    if j + 1 < n and text[j + 1] == "'":
                        buf.append("'")
                        j += 2
                        continue
                    break
                if text[j] == "\n":
                    line += 1
                buf.append(text[j])
                j += 1
            toks.append(Token("STR", "".join(buf), start_line, start, j + 1))
            i = j + 1
        elif ch == "!":
            j = i + 1
            if j < n and text[j] == "'":  # !'dim name'
                k = text.find("'", j + 1)
                k = n if k < 0 else k
                toks.append(Token("DIMREF", text[j + 1:k], line, i, k + 1))
                i = k + 1
            else:
                while j < n and (text[j].isalnum() or text[j] in "_.$}"):
                    j += 1
                toks.append(Token("DIMREF", text[i + 1:j], line, i, j))
                i = j
        elif ch.isalnum() or ch in "_.$":
            j = i
            while j < n and (text[j].isalnum() or text[j] in "_.$"):
                j += 1
            toks.append(Token("NAME", text[i:j], line, i, j))
            i = j
        else:
            two = text[i:i + 2]
            if two in _PUNCT2:
                toks.append(Token("PUNCT", two, line, i, i + 2))
                i += 2
            else:
                toks.append(Token("PUNCT", ch, line, i, i + 1))
                i += 1
    return toks


@dataclass
class AreaItem:
    """One comma-separated part of an area: an element, or a {list}, optionally 'dim': or 'dim':'hier': first."""
    elements: list[str]
    dim: str | None = None
    hier: str | None = None
    dynamic: bool = False  # something other than plain string literals
    tokens: list[Token] = field(default_factory=list, repr=False)


@dataclass
class Arg:
    tokens: list[Token]

    @property
    def literal(self) -> str | None:
        """The string if the argument is exactly one string literal."""
        if len(self.tokens) == 1 and self.tokens[0].kind == "STR":
            return self.tokens[0].value
        return None


@dataclass
class Call:
    name: str  # upper case
    args: list[Arg]
    line: int


@dataclass
class Ref:
    """A shorthand cell reference [...] in the same cube."""
    items: list[AreaItem]
    line: int


@dataclass
class FeederTarget:
    kind: str  # "area" (same cube) or "db"
    area: list[AreaItem] = field(default_factory=list)
    call: Call | None = None
    conditional: bool = False  # the target uses IF or other logic
    tokens: list[Token] = field(default_factory=list)


@dataclass
class Statement:
    kind: str              # rule, feeder, keyword, unknown
    line: int
    text: str
    section: str           # "rules" or "feeders"
    area: list[AreaItem] = field(default_factory=list)
    prefix: str | None = None   # N, C, S
    calls: list[Call] = field(default_factory=list)       # every call, nested ones included
    refs: list[Ref] = field(default_factory=list)         # shorthand refs on the right
    targets: list[FeederTarget] = field(default_factory=list)
    keyword: str | None = None
    rhs: list[Token] = field(default_factory=list)       # rules: after the prefix; feeders: after =>

    @property
    def short(self) -> str:
        t = re.sub(r"\s+", " ", self.text).strip()
        return t if len(t) <= 240 else t[:237] + "..."


@dataclass
class RuleFile:
    statements: list[Statement]
    has_skipcheck: bool
    has_feeders: bool

    @property
    def rules(self) -> list[Statement]:
        return [s for s in self.statements if s.kind == "rule"]

    @property
    def feeders(self) -> list[Statement]:
        return [s for s in self.statements if s.kind == "feeder"]


# ---------------------------------------------------------------------------- helpers
def _match(toks: list[Token], i: int, open_: str, close: str) -> int:
    """Index of the token closing the bracket opened at i (or len(toks) if unbalanced)."""
    depth = 0
    for j in range(i, len(toks)):
        t = toks[j]
        if t.kind == "PUNCT":
            if t.value == open_:
                depth += 1
            elif t.value == close:
                depth -= 1
                if depth == 0:
                    return j
    return len(toks)


def _split_top(toks: list[Token], sep: str = ",") -> list[list[Token]]:
    parts: list[list[Token]] = [[]]
    depth = 0
    for t in toks:
        if t.kind == "PUNCT" and t.value in "([{":
            depth += 1
        elif t.kind == "PUNCT" and t.value in ")]}":
            depth -= 1
        if depth == 0 and t.kind == "PUNCT" and t.value == sep:
            parts.append([])
        else:
            parts[-1].append(t)
    return [p for p in parts if p] if any(parts) else []


def parse_area(toks: list[Token]) -> list[AreaItem]:
    """Tokens between [ and ]."""
    items = []
    for part in _split_top(toks):
        if any(t.kind == "DIMREF" or (t.kind == "NAME" and j + 1 < len(part) and part[j + 1].value == "(")
               for j, t in enumerate(part)):
            items.append(AreaItem([], None, None, True, part))  # computed element: strings inside are arguments
            continue
        strs: list[str] = []
        dynamic = False
        listed: list[str] | None = None
        j = 0
        while j < len(part):
            t = part[j]
            if t.kind == "STR":
                strs.append(t.value)
            elif t.kind == "PUNCT" and t.value == ":":
                pass
            elif t.kind == "PUNCT" and t.value == "{":
                end = _match(part, j, "{", "}")
                listed = []
                for sub in _split_top(part[j + 1:end]):
                    if len(sub) == 1 and sub[0].kind == "STR":
                        listed.append(sub[0].value)
                    else:
                        dynamic = True
                j = end
            else:
                dynamic = True
            j += 1
        if listed is not None:
            dim = strs[0] if strs else None
            hier = strs[1] if len(strs) > 1 else None
            items.append(AreaItem(listed, dim, hier, dynamic, part))
        elif strs:
            elem = strs[-1]
            dim = strs[0] if len(strs) >= 2 else None
            hier = strs[1] if len(strs) >= 3 else None
            items.append(AreaItem([elem], dim, hier, dynamic, part))
        else:
            items.append(AreaItem([], None, None, True, part))
    return items


def _walk(toks: list[Token], calls: list[Call], refs: list[Ref]) -> None:
    """Collect calls and shorthand refs, recursing into arguments."""
    i = 0
    while i < len(toks):
        t = toks[i]
        if t.kind == "NAME" and i + 1 < len(toks) and toks[i + 1].kind == "PUNCT" and toks[i + 1].value == "(":
            end = _match(toks, i + 1, "(", ")")
            inner = toks[i + 2:end]
            args = [Arg(a) for a in _split_top(inner)]
            calls.append(Call(t.value.upper(), args, t.line))
            _walk(inner, calls, refs)
            i = end + 1
            continue
        if t.kind == "PUNCT" and t.value == "[":
            end = _match(toks, i, "[", "]")
            refs.append(Ref(parse_area(toks[i + 1:end]), t.line))
            i = end + 1
            continue
        i += 1


def _statement_tokens(toks: list[Token]) -> list[list[Token]]:
    stmts: list[list[Token]] = [[]]
    depth = 0
    for t in toks:
        if t.kind == "PUNCT" and t.value in "([{":
            depth += 1
        elif t.kind == "PUNCT" and t.value in ")]}":
            depth = max(depth - 1, 0)
        if t.kind == "PUNCT" and t.value == ";" and depth == 0:
            stmts.append([])
        else:
            stmts[-1].append(t)
    return [s for s in stmts if s]


def parse(text: str) -> RuleFile:
    text = text or ""
    toks = tokenize(text)
    out: list[Statement] = []
    section = "rules"
    has_skip = has_feeders = False
    for st in _statement_tokens(toks):
        first = st[0]
        end_pos = st[-1].end
        src = text[first.pos:end_pos]
        if len(st) == 1 and first.kind == "NAME" and first.value.upper() in KEYWORDS:
            kw = first.value.upper()
            if kw == "SKIPCHECK" and section == "rules":
                has_skip = True
            if kw == "FEEDERS":
                section = "feeders"
                has_feeders = True
            out.append(Statement("keyword", first.line, src, section, keyword=kw))
            continue
        if not (first.kind == "PUNCT" and first.value == "["):
            out.append(Statement("unknown", first.line, src, section))
            continue
        close = _match(st, 0, "[", "]")
        area = parse_area(st[1:close])
        rest = st[close + 1:]
        if section == "rules":
            if not rest or rest[0].value != "=":
                out.append(Statement("unknown", first.line, src, section, area=area))
                continue
            rhs = rest[1:]
            prefix = None
            if len(rhs) >= 2 and rhs[0].kind == "NAME" and rhs[0].value.upper() in ("N", "C", "S") \
                    and rhs[1].value == ":":
                prefix = rhs[0].value.upper()
                rhs = rhs[2:]
            calls: list[Call] = []
            refs: list[Ref] = []
            _walk(rhs, calls, refs)
            out.append(Statement("rule", first.line, src, section, area=area, prefix=prefix, calls=calls, refs=refs,
                                 rhs=rhs))
        else:
            if not rest or rest[0].value != "=>":
                out.append(Statement("unknown", first.line, src, section, area=area))
                continue
            calls = []
            refs = []
            targets = []
            for part in _split_top(rest[1:]):
                pc: list[Call] = []
                pr: list[Ref] = []
                _walk(part, pc, pr)
                calls.extend(pc)
                refs.extend(pr)
                if part[0].kind == "PUNCT" and part[0].value == "[":
                    end = _match(part, 0, "[", "]")
                    targets.append(FeederTarget("area", area=parse_area(part[1:end]),
                                                conditional=end + 1 < len(part), tokens=part))
                elif part[0].kind == "NAME" and part[0].value.upper() == "DB" and pc:
                    db = pc[0]
                    cond = any(c.name != "DB" for c in pc) or db.args and db.args[0].literal is None
                    targets.append(FeederTarget("db", call=db, conditional=bool(cond), tokens=part))
                else:
                    targets.append(FeederTarget("area", conditional=True, tokens=part))
            out.append(Statement("feeder", first.line, src, section, area=area, calls=calls, refs=refs,
                                 targets=targets, rhs=rest[1:]))
    return RuleFile(out, has_skip, has_feeders)
