"""Static analysis of TurboIntegrator code: which cubes, dimensions and processes a process reads, writes or calls.

It does not run TI. It works out, for each string variable, the set of values it could hold, then reads the object
name arguments of known functions through those sets:

    sCube = 'Sales';                     CellPutN(v, sCube, ...)        -> writes cube Sales      (exact)
    sCube = pCube;  (pCube default Sales)                                -> writes cube Sales      (default)
    sCube = 'Sales ' | pVersion;                                         -> writes cube 'Sales *'  (pattern)
    sCube = CellGetS('_S-Assumption', 'Cube', 'Value');                  -> live lookup, when asked
    sCube.GL = 'General Ledger';  Expand('%sCube.GL%')                   -> exact

Rules of the evaluation:
  * the four tabs are read in order (Prolog, Metadata, Data, Epilog), each statement once;
  * outside IF and WHILE an assignment replaces the variable's values; inside, it adds to them (either branch may run);
  * anything not understood becomes '*' (unknown part), so a name is never guessed;
  * value sets are capped at MAX_VALUES; beyond that the variable becomes '*'.

Each value carries how it was found: literal, default (a parameter's default value), lookup (a cell read from the
source server) or unknown. A reference's confidence is the weakest of those.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

MAX_VALUES = 64
WILD = "*"
ORIGIN_RANK = {"literal": 0, "default": 1, "lookup": 2, "unknown": 3}
TABS = (("PrologProcedure", "Prolog"), ("MetadataProcedure", "Metadata"), ("DataProcedure", "Data"),
        ("EpilogProcedure", "Epilog"))

# function (lower case) -> list of (argument index, object type, action)
FUNCTIONS: dict[str, list[tuple[int, str, str]]] = {}


def _f(names: str, *specs: tuple[int, str, str]) -> None:
    for n in names.split():
        FUNCTIONS[n.lower()] = list(specs)


# cubes written
_f("CellPutN CellPutS CellIncrementN CellPutProportionalSpread", (1, "cube", "writes"))
_f("CubeClearData ViewZeroOut CubeSetLogChanges CubeDestroy CubeUnload CubeDataReservationAcquire",
   (0, "cube", "writes"))
_f("CubeCreate", (0, "cube", "writes"), (1, "dim", "reads"), (2, "dim", "reads"), (3, "dim", "reads"),
   (4, "dim", "reads"), (5, "dim", "reads"), (6, "dim", "reads"), (7, "dim", "reads"), (8, "dim", "reads"))
# cubes read
_f("CellGetN CellGetS CellIsUpdateable CubeExists ViewCreate ViewCreateByMDX ViewExists ViewDestroy "
   "ViewExtractSkipCalcsSet ViewExtractSkipRuleValuesSet ViewExtractSkipZeroesSet ViewExtractSkipConsolidatedStringsSet "
   "ViewColumnDimensionSet ViewRowDimensionSet ViewTitleDimensionSet ViewTitleElementSet ViewColumnSuppressZeroesSet "
   "ViewRowSuppressZeroesSet ViewSuppressZeroesSet ViewMDXSet CubeGetLogChanges",
   (0, "cube", "reads"))
_f("ViewSubsetAssign", (0, "cube", "reads"), (2, "dim", "reads"))
# dimensions written
_f("DimensionElementInsert DimensionElementInsertDirect DimensionElementComponentAdd "
   "DimensionElementComponentAddDirect DimensionElementComponentDelete DimensionElementDelete "
   "DimensionElementDeleteDirect DimensionDeleteAllElements DimensionCreate DimensionDestroy DimensionSortOrder "
   "DimensionTopElementInsert DimensionTopElementInsertDirect DimensionHierarchyCreate "
   "HierarchyElementInsert HierarchyElementInsertDirect HierarchyElementComponentAdd "
   "HierarchyElementComponentAddDirect HierarchyElementDelete HierarchyDeleteAllElements HierarchyCreate "
   "HierarchyDestroy HierarchySortOrder AttrInsert AttrDelete ElementAttrInsert ElementAttrDelete "
   "SubsetCreate SubsetDestroy SubsetElementInsert SubsetElementDelete SubsetDeleteAllElements "
   "HierarchySubsetCreate HierarchySubsetElementInsert",
   (0, "dim", "writes"))
_f("AttrPutS AttrPutN ElementAttrPutS ElementAttrPutN", (1, "dim", "writes"))
# dimensions read
_f("AttrS AttrN ElementAttrS ElementAttrN DimIx DimNm DimSiz ElPar ElParN ElLev ElComp ElCompN ElType ElIsAnc "
   "ElIsComp ElIsPar ElWeight DType DimensionExists ElementIndex ElementName ElementType ElementCount "
   "ElementLevel ElementParent ElementParentCount ElementComponent ElementComponentCount ElementIsAncestor "
   "ElementIsComponent ElementIsParent ElementWeight HierarchyExists SubsetGetSize SubsetGetElementName "
   "SubsetExists SubsetIsAllSet SubsetAliasSet SubsetMDXSet HierarchySubsetGetSize HierarchySubsetGetElementName "
   "HierarchyElementExists DimensionElementExists",
   (0, "dim", "reads"))
# processes called
_f("ExecuteProcess RunProcess", (0, "process", "calls"))

MDX_ARGS = {"subsetcreatebymdx": 1, "viewcreatebymdx": 2, "subsetmdxset": 2, "viewmdxset": 2}
CONFIG_LOOKUP = {"cellgets"}


# ---------------------------------------------------------------------------- tokens
@dataclass
class Tok:
    kind: str  # STR NUM NAME OP
    value: str
    line: int


_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.$]*")
_NUM = re.compile(r"\d+(?:\.\d+)?")
_OPS2 = ("@<>", "@<=", "@>=", "@=", "@<", "@>", "<>", "<=", ">=")


def tokenize(code: str) -> list[Tok]:
    out: list[Tok] = []
    i, n, line = 0, len(code), 1
    while i < n:
        ch = code[i]
        if ch == "\n":
            line += 1
            i += 1
        elif ch in " \t\r":
            i += 1
        elif ch == "#":
            while i < n and code[i] != "\n":
                i += 1
        elif ch == "'":
            j, buf, start = i + 1, [], line
            while j < n:
                if code[j] == "'":
                    if j + 1 < n and code[j + 1] == "'":
                        buf.append("'")
                        j += 2
                        continue
                    break
                if code[j] == "\n":
                    line += 1
                buf.append(code[j])
                j += 1
            out.append(Tok("STR", "".join(buf), start))
            i = j + 1
        elif ch == '"':  # not TI syntax, but tolerate it
            j = code.find('"', i + 1)
            j = n if j < 0 else j
            out.append(Tok("STR", code[i + 1:j], line))
            i = j + 1
        else:
            m = _NAME.match(code, i)
            if m:
                out.append(Tok("NAME", m.group(0), line))
                i = m.end()
                continue
            m = _NUM.match(code, i)
            if m:
                out.append(Tok("NUM", m.group(0), line))
                i = m.end()
                continue
            for op in _OPS2:
                if code.startswith(op, i):
                    out.append(Tok("OP", op, line))
                    i += len(op)
                    break
            else:
                out.append(Tok("OP", ch, line))
                i += 1
    return out


def statements(toks: list[Tok]) -> list[list[Tok]]:
    out: list[list[Tok]] = [[]]
    depth = 0
    for t in toks:
        if t.kind == "OP" and t.value == "(":
            depth += 1
        elif t.kind == "OP" and t.value == ")":
            depth = max(0, depth - 1)
        if t.kind == "OP" and t.value == ";" and depth == 0:
            out.append([])
        else:
            out[-1].append(t)
    return [s for s in out if s]


def _match(toks: list[Tok], i: int) -> int:
    depth = 0
    for j in range(i, len(toks)):
        if toks[j].kind == "OP" and toks[j].value == "(":
            depth += 1
        elif toks[j].kind == "OP" and toks[j].value == ")":
            depth -= 1
            if depth == 0:
                return j
    return len(toks) - 1


def split_args(toks: list[Tok]) -> list[list[Tok]]:
    parts: list[list[Tok]] = [[]]
    depth = 0
    for t in toks:
        if t.kind == "OP" and t.value == "(":
            depth += 1
        elif t.kind == "OP" and t.value == ")":
            depth -= 1
        if t.kind == "OP" and t.value == "," and depth == 0:
            parts.append([])
        else:
            parts[-1].append(t)
    return parts if any(parts) else []


def text_of(toks: list[Tok]) -> str:
    out = []
    for t in toks:
        out.append("'" + t.value.replace("'", "''") + "'" if t.kind == "STR" else t.value)
    return " ".join(out).replace(" ( ", "(").replace(" )", ")").replace(" , ", ", ")


# ---------------------------------------------------------------------------- values
Val = dict[str, str]  # template -> origin; '*' in a template is an unknown part


def unknown() -> Val:
    return {WILD: "unknown"}


def worst(*origins: str) -> str:
    return max(origins, key=lambda o: ORIGIN_RANK.get(o, 3)) if origins else "literal"


def merge(a: Val, b: Val) -> Val:
    out = dict(a)
    for t, o in b.items():
        out[t] = o if t not in out else min(out[t], o, key=lambda x: ORIGIN_RANK.get(x, 3))
    return cap(out)


def cap(v: Val) -> Val:
    if len(v) > MAX_VALUES:
        return unknown()
    return v


def concat(parts: list[Val]) -> Val:
    acc: Val = {"": "literal"}
    for p in parts:
        nxt: Val = {}
        for t1, o1 in acc.items():
            for t2, o2 in p.items():
                t = _squash(t1 + t2)
                nxt[t] = worst(o1, o2) if t not in nxt else min(nxt[t], worst(o1, o2),
                                                                 key=lambda x: ORIGIN_RANK.get(x, 3))
        acc = nxt
        if len(acc) > MAX_VALUES:
            return unknown()
    return acc


def _squash(t: str) -> str:
    while WILD + WILD in t:
        t = t.replace(WILD + WILD, WILD)
    return t


# ---------------------------------------------------------------------------- results
@dataclass
class TiRef:
    action: str        # reads, writes, calls
    obj_type: str      # cube, dim, process
    template: str      # the name, or a pattern with '*'
    confidence: str    # exact, default, lookup, pattern, unresolved
    function: str
    tab: str
    line: int
    expr: str          # the argument as written

    @property
    def is_pattern(self) -> bool:
        return WILD in self.template


@dataclass
class TiAnalysis:
    process: str
    refs: list[TiRef] = field(default_factory=list)
    lookups_needed: set[tuple[str, tuple[str, ...]]] = field(default_factory=set)
    datasource: dict[str, Any] = field(default_factory=dict)

    def targets(self, obj_type: str, action: str | None = None) -> list[TiRef]:
        return [r for r in self.refs if r.obj_type == obj_type and (action is None or r.action == action)]


def confidence_of(template: str, origin: str) -> str:
    if template == WILD:
        return "unresolved"
    if WILD in template:
        return "pattern"
    return {"literal": "exact", "default": "default", "lookup": "lookup"}.get(origin, "unresolved")


# ---------------------------------------------------------------------------- analyser
class Analyser:
    def __init__(self, body: dict[str, Any], *, lookups: dict[tuple[str, tuple[str, ...]], str] | None = None
                 ) -> None:
        self.body = body
        self.name = body.get("Name", "")
        self.lookups = lookups or {}
        self.env: dict[str, Val] = {}
        self.result = TiAnalysis(self.name)
        self._tab = ""
        self._seen: set[tuple] = set()

    def run(self) -> TiAnalysis:
        for p in self.body.get("Parameters") or []:
            pname = (p.get("Name") or "").lower()
            if not pname:
                continue
            v = p.get("Value")
            if isinstance(v, str) and v != "":
                self.env[pname] = {v: "default"}
            else:
                self.env[pname] = unknown()
        for var in self.body.get("Variables") or []:
            if var.get("Name"):
                self.env[var["Name"].lower()] = unknown()
        ds = self.body.get("DataSource") or {}
        self.env["datasourcenameforserver"] = ({ds["dataSourceNameForServer"]: "literal"}
                                               if ds.get("dataSourceNameForServer") else unknown())
        for tab_key, tab_name in TABS:
            self._tab = tab_name
            self._run_code(self.body.get(tab_key) or "")
        self._datasource(ds)
        return self.result

    # -------------------------------------------------------------- statements
    def _run_code(self, code: str) -> None:
        depth = 0
        for st in statements(tokenize(code)):
            first = st[0]
            head = first.value.lower() if first.kind == "NAME" else ""
            if head in ("if", "while") and len(st) > 1 and st[1].value == "(":
                self._scan_calls(st[1:], depth + 1)
                depth += 1
                continue
            if head == "elseif":
                self._scan_calls(st[1:], depth)
                continue
            if head == "else" and len(st) == 1:
                continue
            if head in ("endif", "end") and len(st) == 1:
                depth = max(0, depth - 1)
                continue
            if first.kind == "NAME" and len(st) >= 2 and st[1].kind == "OP" and st[1].value == "=":
                rhs = st[2:]
                self._scan_calls(rhs, depth)
                val = self.eval(rhs)
                var = head
                self.env[var] = merge(self.env.get(var, {}), val) if depth > 0 and var in self.env else val
                continue
            self._scan_calls(st, depth)

    # -------------------------------------------------------------- expressions
    def eval(self, toks: list[Tok]) -> Val:
        if not toks:
            return unknown()
        parts = self._split_concat(toks)
        if len(parts) > 1:
            return concat([self.eval(p) for p in parts])
        t = toks[0]
        if len(toks) == 1:
            if t.kind == "STR":
                return {t.value: "literal"}
            if t.kind == "NAME":
                return dict(self.env.get(t.value.lower(), unknown()))
            return unknown()
        if t.kind == "OP" and t.value == "(" and _match(toks, 0) == len(toks) - 1:
            return self.eval(toks[1:-1])
        if t.kind == "NAME" and toks[1].kind == "OP" and toks[1].value == "(" and _match(toks, 1) == len(toks) - 1:
            return self._call(t.value.lower(), split_args(toks[2:-1]))
        return unknown()

    @staticmethod
    def _split_concat(toks: list[Tok]) -> list[list[Tok]]:
        parts: list[list[Tok]] = [[]]
        depth = 0
        for t in toks:
            if t.kind == "OP" and t.value == "(":
                depth += 1
            elif t.kind == "OP" and t.value == ")":
                depth -= 1
            if t.kind == "OP" and t.value == "|" and depth == 0:
                parts.append([])
            else:
                parts[-1].append(t)
        return parts

    def _literal_num(self, toks: list[Tok]) -> int | None:
        if len(toks) == 1 and toks[0].kind == "NUM":
            try:
                return int(float(toks[0].value))
            except ValueError:
                return None
        return None

    def _call(self, fn: str, args: list[list[Tok]]) -> Val:
        if fn == "expand" and args:
            return self._expand(self.eval(args[0]))
        if fn in ("trim", "upper", "lower", "capit") and args:
            f = {"trim": str.strip, "upper": str.upper, "lower": str.lower, "capit": str.title}[fn]
            return {(t if t == WILD else f(t)): o for t, o in self.eval(args[0]).items()}
        if fn == "getprocessname" and not args:
            return {self.name: "literal"}
        if fn == "subst" and len(args) == 3:
            return self._subst(args)
        if fn in CONFIG_LOOKUP and len(args) >= 2:
            return self._lookup(args)
        return unknown()

    def _expand(self, v: Val) -> Val:
        out: Val = {}
        for tmpl, origin in v.items():
            pieces = re.split(r"(%[A-Za-z_][A-Za-z0-9_.$]*%)", tmpl)
            vals: list[Val] = []
            for p in pieces:
                if p.startswith("%") and p.endswith("%") and len(p) > 2:
                    vals.append(dict(self.env.get(p[1:-1].lower(), unknown())))
                elif p:
                    vals.append({p: origin})
            for t, o in concat(vals).items():
                out[t] = worst(o, origin)
        return cap(out)

    def _subst(self, args: list[list[Tok]]) -> Val:
        src = self.eval(args[0])
        start = self._literal_num(args[1])
        length = self._literal_num(args[2])
        # SUBST(x, 1, LONG(x) - N): x without its last N characters (the '-Caller' convention)
        lt = args[2]
        if length is None and len(lt) >= 6 and lt[0].kind == "NAME" and lt[0].value.lower() == "long" \
                and lt[1].value == "(":
            end = _match(lt, 1)
            inner = lt[2:end]
            rest = lt[end + 1:]
            n = self._literal_num(rest[1:]) if len(rest) == 2 and rest[0].value == "-" else None
            if n is not None and start == 1 and text_of(inner).lower() == text_of(args[0]).lower():
                return {(t[:-n] if WILD not in t and len(t) > n else WILD): o for t, o in src.items()}
        if start is not None and length is not None:
            return {(t[start - 1:start - 1 + length] if WILD not in t else WILD): o for t, o in src.items()}
        return unknown()

    def _lookup(self, args: list[list[Tok]]) -> Val:
        vals = [self.eval(a) for a in args]
        if all(len(v) == 1 and WILD not in next(iter(v)) for v in vals):
            cube = next(iter(vals[0]))
            coords = tuple(next(iter(v)) for v in vals[1:])
            key = (cube, coords)
            if key in self.lookups and self.lookups[key] not in (None, ""):
                return {str(self.lookups[key]): "lookup"}
            self.result.lookups_needed.add(key)
        return unknown()

    # -------------------------------------------------------------- references
    def _scan_calls(self, toks: list[Tok], depth: int) -> None:
        i = 0
        while i < len(toks):
            t = toks[i]
            if t.kind == "NAME" and i + 1 < len(toks) and toks[i + 1].kind == "OP" and toks[i + 1].value == "(":
                end = _match(toks, i + 1)
                args = split_args(toks[i + 2:end])
                fn = t.value.lower()
                for idx, typ, action in FUNCTIONS.get(fn, []):
                    if idx < len(args) and args[idx]:
                        self._add(action, typ, self.eval(args[idx]), t.value, t.line, args[idx])
                if fn in MDX_ARGS and MDX_ARGS[fn] < len(args):
                    self._mdx_refs(self.eval(args[MDX_ARGS[fn]]), t.value, t.line)
                self._scan_calls(toks[i + 2:end], depth)
                i = end + 1
                continue
            i += 1

    def _add(self, action: str, typ: str, val: Val, fn: str, line: int, arg: list[Tok]) -> None:
        expr = text_of(arg)
        for tmpl, origin in val.items():
            if typ == "process" and tmpl.lower() == self.name.lower():
                continue
            key = (action, typ, tmpl.lower(), fn.lower(), self._tab, line)
            if key in self._seen:
                continue
            self._seen.add(key)
            self.result.refs.append(TiRef(action, typ, tmpl, confidence_of(tmpl, origin), fn, self._tab, line, expr))

    def _mdx_refs(self, val: Val, fn: str, line: int) -> None:
        for tmpl, origin in val.items():
            if WILD == tmpl:
                continue
            for name in re.findall(r"\[((?:[^\]]|\]\])+)\]", tmpl):
                name = name.replace("]]", "]")
                if WILD in name:
                    continue
                key = ("reads", "mdxname", name.lower(), line)
                if key in self._seen:
                    continue
                self._seen.add(key)
                self.result.refs.append(TiRef("reads", "mdxname", name, confidence_of(name, origin), fn,
                                              self._tab, line, tmpl[:200]))

    def _datasource(self, ds: dict[str, Any]) -> None:
        typ = (ds.get("Type") or "").lower()
        self.result.datasource = {k: v for k, v in ds.items() if "password" not in k.lower()}
        dsn = self.env.get("datasourcenameforserver") or unknown()
        assigned_type = self.env.get("datasourcetype") or {}
        if any(t.upper() == "VIEW" for t in assigned_type):
            typ = "tm1cubeview"
        elif any(t.upper() == "SUBSET" for t in assigned_type):
            typ = "tm1dimensionsubset"
        if typ in ("tm1cubeview", "view"):
            self._add_ds("cube", dsn)
        elif typ in ("tm1dimensionsubset", "subset"):
            self._add_ds("dim", dsn)

    def _add_ds(self, typ: str, val: Val) -> None:
        for tmpl, origin in val.items():
            self.result.refs.append(TiRef("reads", typ, tmpl, confidence_of(tmpl, origin), "DataSource",
                                          "Data source", 0, "data source"))


def analyse(body: dict[str, Any], lookups: dict[tuple[str, tuple[str, ...]], str] | None = None) -> TiAnalysis:
    return Analyser(body, lookups=lookups).run()
