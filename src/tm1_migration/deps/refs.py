"""Names referenced by rules and by MDX (views and dynamic subsets). Built on TM1 Health Check's rule parser."""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..rules.parser import parse
from .ti import FUNCTIONS

# Rule functions whose first argument is a dimension name (same list as the TI read functions, plus a few
# that only exist in rules).
RULE_DIM_FUNCS = {f.upper() for f, specs in FUNCTIONS.items() if any(i == 0 and t == "dim" and a == "reads"
                                                                      for i, t, a in specs)}
RULE_DIM_FUNCS |= {"ATTRS", "ATTRN", "DIMNM", "DIMIX", "DIMSIZ", "ELPAR", "ELPARN", "ELLEV", "ELCOMP", "ELCOMPN",
                   "ELISANC", "ELISPAR", "ELISCOMP", "ELWEIGHT", "DTYPE", "TABDIM", "ELEMENTATTRS", "ELEMENTATTRN"}
MDX_NAME = re.compile(r"\[((?:[^\]]|\]\])+)\]")


@dataclass
class RuleRef:
    kind: str        # "db" (rule reads a cube), "feeder" (feeds a cube), "dim" (dimension function)
    name: str | None  # None when not a plain literal
    function: str
    line: int
    text: str        # the statement, shortened


def rule_refs(text: str) -> list[RuleRef]:
    out: list[RuleRef] = []
    seen: set[tuple] = set()
    for st in parse(text).statements:
        if st.kind not in ("rule", "feeder"):
            continue
        feeder_calls = {id(t.call) for t in st.targets if t.kind == "db" and t.call is not None}
        for call in st.calls:
            if call.name == "DB" and call.args:
                kind = "feeder" if id(call) in feeder_calls else "db"
                name = call.args[0].literal
            elif call.name in RULE_DIM_FUNCS and call.args:
                kind, name = "dim", call.args[0].literal
            else:
                continue
            key = (kind, (name or "").lower(), call.name)
            if key in seen and name is not None:
                continue
            seen.add(key)
            out.append(RuleRef(kind, name, call.name, call.line, st.short))
    return out


def mdx_names(mdx: str | None) -> set[str]:
    """Every bracketed name in an MDX expression, e.g. {'Region', 'Total', 'Sales'}."""
    if not mdx:
        return set()
    return {m.replace("]]", "]") for m in MDX_NAME.findall(mdx)}
