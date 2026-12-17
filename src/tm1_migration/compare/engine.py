"""Compare one object on Source with the same object on Target: a status, line counts, findings and diffs.

Statuses: New, Same, Differs, Blocker, Error (and Unresolved, which comes from dependency discovery, not here).
Warnings do not change the status; they are listed as findings with level "warning".
"""

from __future__ import annotations

import difflib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from ..core import known_issues
from ..tm1.objects import Ref
from ..tm1.reader import TI_SECTION_NAMES, PROC_TABS

STATUSES = ("New", "Differs", "Blocker", "Same", "Skipped", "Unresolved", "Error", "Not compared")
# Skipped: too many members to compare element by element (see the member limit in Settings)

DRIVE_PATH = re.compile(r"'(?:[A-Za-z]:\\|\\\\)[^']*'")


@dataclass
class Finding:
    level: str   # blocker, warning, info
    text: str


@dataclass
class Result:
    status: str
    plus: int = 0
    minus: int = 0
    findings: list[Finding] = field(default_factory=list)
    action: str = ""  # what a deploy would do: Add, Overwrite, Replace, Add members, Skip, Blocked

    @property
    def summary(self) -> str:
        return "; ".join(f.text for f in self.findings)

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "plus": self.plus, "minus": self.minus, "action": self.action,
                "findings": [{"level": f.level, "text": f.text} for f in self.findings]}


NOT_ON_V12 = "Not on v12"  # a known v11-to-v12 issue (Settings) stops the deploy
ACTIONS = ("Add", "Overwrite", "Replace", "Add members", "Skip", "Blocked", NOT_ON_V12)


def deploy_action(ref: Ref, res: Result, replace: bool = False) -> str:
    """What the migration phase will do with this item, from its compare result (George's rules, 2026-12-16):
    new objects are added; existing cubes are never recreated (Same = skip, changed = blocked); dimensions only
    gain members; rules, processes, views, subsets and chores are overwritten; a view or subset whose type
    changed is replaced (deleted and created again)."""
    if res.status == "New":
        return "Add"
    if res.status == "Skipped" and ref.type == "dim":
        return "Add members"  # over the member limit: the deploy reads all members and adds any that are missing
    if res.status in ("Same", "Skipped"):
        return "Skip"
    if res.status == "Blocker":
        return "Blocked"
    if res.status != "Differs":
        return ""
    if ref.type == "cube":
        return "Blocked"
    if ref.type == "dim":
        return "Add members"
    return "Replace" if replace else "Overwrite"


def _kind(ref: Ref, body: dict[str, Any]) -> str:
    if ref.type == "view":
        return body.get("Type") or ("MDX" if body.get("MDX") else "Native")
    if ref.type == "subset":
        return "dynamic" if body.get("Expression") else "static"
    return ""


def is_v12(version: str | None) -> bool:
    try:
        return int((version or "").split(".")[0]) >= 12
    except ValueError:
        return False


# ---------------------------------------------------------------------------- text forms for diffs
def text_form(obj: dict[str, Any] | None) -> str:
    """The text a person reads in the diff: rules text, TI by section, or pretty JSON for everything else."""
    if obj is None:
        return ""
    ref = Ref.parse(obj["ref"])
    b = obj["body"]
    if ref.type == "rules":
        return b.get("Rules", "")
    if ref.type == "process":
        parts = []
        for tab in PROC_TABS:
            parts.append(f"#SECTION {TI_SECTION_NAMES[tab]}\n{b.get(tab) or ''}")
        rest = {k: v for k, v in b.items() if k not in PROC_TABS}
        parts.append("#PROPERTIES\n" + json.dumps(rest, indent=2, sort_keys=True, ensure_ascii=False))
        return "\n\n".join(parts)
    if ref.type == "dim":
        return dim_text(b)
    return json.dumps(b, indent=2, sort_keys=True, ensure_ascii=False)


def dim_text(b: dict[str, Any]) -> str:
    """A dimension as sorted lines, so a text diff of two dimensions is readable."""
    lines = []
    for h, hb in sorted(b.get("Hierarchies", {}).items(), key=lambda kv: kv[0].lower()):
        lines.append(f"[hierarchy] {h}")
        if "Truncated" in hb:
            lines.append(f"  (too large to list: {hb['Truncated']:,} elements)")
        for a, t in sorted(hb.get("Attributes", {}).items()):
            lines.append(f"  attribute {a} ({t})")
        for e, t in sorted(hb.get("Elements", {}).items(), key=lambda kv: kv[0].lower()):
            lines.append(f"  element {e} ({t})")
        for pc, w in sorted(hb.get("Edges", {}).items(), key=lambda kv: kv[0].lower()):
            p, c = pc.split("\t", 1)
            lines.append(f"  edge {p} > {c} weight {w}")
        for e, vals in sorted(hb.get("AttributeValues", {}).items(), key=lambda kv: kv[0].lower()):
            for a, v in sorted(vals.items()):
                lines.append(f"  value {e}.{a} = {v}")
    return "\n".join(lines)


def line_counts(a: str, b: str) -> tuple[int, int]:
    """(+lines on Source, -lines from Target): what deploying Source would add and remove."""
    plus = minus = 0
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, b.splitlines(), a.splitlines(), autojunk=False).get_opcodes():
        if op in ("replace", "delete"):
            minus += i2 - i1
        if op in ("replace", "insert"):
            plus += j2 - j1
    return plus, minus


def side_by_side(src: str, tgt: str, context: int | None = 3) -> list[dict[str, Any]]:
    """Rows for a side-by-side diff: {tag, tl, tn, sl, sn} with Target on the left and Source on the right.
    tag is equal, replace, delete (only on Target), insert (only on Source) or skip (lines folded away)."""
    a, b = tgt.splitlines(), src.splitlines()
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    rows: list[dict[str, Any]] = []
    groups = sm.get_grouped_opcodes(context) if context is not None else [sm.get_opcodes()]
    last = 0
    for g in groups:
        if g and g[0][1] > last:
            rows.append({"tag": "skip", "tl": f"... {g[0][1] - last} unchanged lines ...", "sl": ""})
        for op, i1, i2, j1, j2 in g:
            if op == "equal":
                for k in range(i2 - i1):
                    rows.append({"tag": "equal", "tn": i1 + k + 1, "tl": a[i1 + k], "sn": j1 + k + 1, "sl": b[j1 + k]})
            else:
                n = max(i2 - i1, j2 - j1)
                for k in range(n):
                    ta = a[i1 + k] if i1 + k < i2 else None
                    sb = b[j1 + k] if j1 + k < j2 else None
                    tag = "replace" if ta is not None and sb is not None else "delete" if ta is not None else "insert"
                    rows.append({"tag": tag, "tn": i1 + k + 1 if ta is not None else "", "tl": ta or "",
                                 "sn": j1 + k + 1 if sb is not None else "", "sl": sb or ""})
            last = i2
    if not rows and a == b:
        return []
    if last < len(a):
        rows.append({"tag": "skip", "tl": f"... {len(a) - last} unchanged lines ...", "sl": ""})
    return rows


# ---------------------------------------------------------------------------- dimension diff
def dimension_diff(src: dict[str, Any], tgt: dict[str, Any]) -> list[dict[str, Any]]:
    """Element-level changes per hierarchy: what a deploy would add or change, and what exists only on Target
    (which a deploy never deletes)."""
    rows: list[dict[str, Any]] = []
    sh, th = src.get("Hierarchies", {}), tgt.get("Hierarchies", {})
    tl = {h.lower(): h for h in th}
    for h, sb in sh.items():
        tb = th.get(tl.get(h.lower(), ""), None)
        if tb is None:
            rows.append({"hierarchy": h, "item": "(whole hierarchy)", "change": "New hierarchy",
                         "source": f"{len(sb.get('Elements', {}))} elements", "target": ""})
            continue
        if "Truncated" in sb or "Truncated" in tb:
            rows.append({"hierarchy": h, "item": "(too many members)", "change": "Not compared",
                         "source": f"{sb['Truncated']:,} members" if "Truncated" in sb else "",
                         "target": f"{tb['Truncated']:,} members" if "Truncated" in tb else ""})
            continue
        se, te = _lower_map(sb.get("Elements", {})), _lower_map(tb.get("Elements", {}))
        for k, (name, typ) in se.items():
            if k not in te:
                rows.append({"hierarchy": h, "item": name, "change": "Element added", "source": typ, "target": ""})
            elif te[k][1] != typ:
                rows.append({"hierarchy": h, "item": name, "change": "Element type changed", "source": typ,
                             "target": te[k][1]})
        for k, (name, typ) in te.items():
            if k not in se:
                rows.append({"hierarchy": h, "item": name, "change": "Only on Target (kept)", "source": "",
                             "target": typ})
        sedge, tedge = _lower_map(sb.get("Edges", {})), _lower_map(tb.get("Edges", {}))
        for k, (pc, w) in sedge.items():
            p, c = pc.split("\t", 1)
            if k not in tedge:
                rows.append({"hierarchy": h, "item": f"{p} > {c}", "change": "Parent link added", "source": w,
                             "target": ""})
            elif float(tedge[k][1]) != float(w):
                rows.append({"hierarchy": h, "item": f"{p} > {c}", "change": "Weight changed", "source": w,
                             "target": tedge[k][1]})
        for k, (pc, w) in tedge.items():
            if k not in sedge:
                p, c = pc.split("\t", 1)
                rows.append({"hierarchy": h, "item": f"{p} > {c}", "change": "Parent link only on Target",
                             "source": "", "target": w})
        sa, ta = _lower_map(sb.get("Attributes", {})), _lower_map(tb.get("Attributes", {}))
        for k, (a, t) in sa.items():
            if k not in ta:
                rows.append({"hierarchy": h, "item": a, "change": "Attribute added", "source": t, "target": ""})
            elif ta[k][1] != t:
                rows.append({"hierarchy": h, "item": a, "change": "Attribute type changed", "source": t,
                             "target": ta[k][1]})
        # TM1 ignores case and spaces in element and attribute names, so match on that form on both sides
        sv, tv = sb.get("AttributeValues", {}), _lower_map(tb.get("AttributeValues", {}))
        for e, vals in sv.items():
            tvals = tv.get(_nk(e), (e, {}))[1]
            tvl = {_nk(key): v for key, v in tvals.items()}
            for a, v in vals.items():
                tval = tvl.get(_nk(a), "")
                if not _same_value(v, tval):
                    rows.append({"hierarchy": h, "item": f"{e} . {a}", "change": "Attribute value",
                                 "source": v, "target": tval})
    for h in th:
        if h.lower() not in {x.lower() for x in sh}:
            rows.append({"hierarchy": h, "item": "(whole hierarchy)", "change": "Only on Target (kept)",
                         "source": "", "target": ""})
    return rows


def _nk(name: str) -> str:
    """A TM1 name as TM1 compares it: case and spaces ignored."""
    return name.lower().replace(" ", "")


def _lower_map(d: dict[str, Any]) -> dict[str, tuple[str, Any]]:
    return {_nk(key): (key, v) for key, v in d.items()}


def _same_value(a: Any, b: Any) -> bool:
    """Attribute values: 1 and 1.0 are the same number."""
    if a == b:
        return True
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------- compare
def compare(ref: Ref, src: dict[str, Any] | None, tgt: dict[str, Any] | None, *,
            target_version: str = "") -> Result:
    res = _compare(ref, src, tgt, target_version=target_version)
    replace = False
    if src is not None and tgt is not None and ref.type in ("view", "subset"):
        sk, tk = _kind(ref, src["body"]), _kind(ref, tgt["body"])
        if sk != tk:
            replace = True
            what = "View" if ref.type == "view" else "Subset"
            res.findings.insert(0, Finding("warning", f"{what} type changed: {tk} on Target, {sk} on Source; "
                                                      "a deploy replaces it"))
    res.action = deploy_action(ref, res, replace)
    if src is not None and is_v12(target_version):
        _v12_issues(ref, src, res)
    if ref.type == "cube" and res.action == "Blocked" and not any("later phase" in f.text for f in res.findings):
        res.findings.append(Finding("info", "Existing cubes are never recreated by a deploy; a structure change is "
                                            "left for a later phase"))
    return res


def _compare(ref: Ref, src: dict[str, Any] | None, tgt: dict[str, Any] | None, *,
             target_version: str = "") -> Result:
    if src is None:
        return Result("Error", findings=[Finding("blocker", "Not found on Source")])
    findings = _warnings(ref, src, target_version)
    if tgt is None:
        res = Result("New", findings=findings)
        res.plus = len(text_form(src).splitlines())
        return res
    if src["body"] == tgt["body"] or _same(ref, src["body"], tgt["body"]):
        return Result("Same", findings=[f for f in findings if f.level != "info"])
    res = Result("Differs", findings=findings)
    if ref.type == "cube":
        sd = [d for d in src["body"]["Dimensions"] if d.lower() != "sandboxes"]
        td = [d for d in tgt["body"]["Dimensions"] if d.lower() != "sandboxes"]
        if [d.lower().replace(" ", "") for d in sd] != [d.lower().replace(" ", "") for d in td]:
            res.status = "Blocker"
            res.findings.insert(0, Finding("blocker", "Cube exists on Target with different dimensions or a different "
                                                      "order; TM1 cannot change that in place"))
        else:
            return Result("Same", findings=findings)
    if ref.type == "dim":
        rows = dimension_diff(src["body"], tgt["body"])
        kept = sum(1 for r in rows if r["change"].startswith("Only on Target") and r["item"] != "(whole hierarchy)")
        add = sum(1 for r in rows if r["change"] in ("Element added", "Parent link added", "Attribute added",
                                                     "Attribute value", "Weight changed", "New hierarchy"))
        types = sum(1 for r in rows if r["change"] == "Element type changed")
        res.plus = add + types
        res.minus = 0
        if kept:
            res.findings.append(Finding("warning", f"{kept} element(s) or link(s) only on Target; kept, never deleted"))
        if types:
            res.findings.append(Finding("warning", f"{types} element type change(s)"))
        skipped = [r["hierarchy"] for r in rows if r["change"] == "Not compared"]
        if skipped:
            res.findings.append(Finding("info", "Elements not compared (over the member limit): "
                                                + ", ".join(skipped)))
        if not add and not types:
            res.status = "Skipped" if skipped else "Same"
        return res
    if ref.type == "subset" and ("ElementCount" in src["body"] or "ElementCount" in tgt["body"]):
        sb, tb = src["body"], tgt["body"]
        if (sb.get("Expression") or "") != (tb.get("Expression") or ""):
            pass  # the type-change finding is added by compare()
        else:
            res.status = "Skipped"
            res.findings.append(Finding("info", f"Static subset with {sb.get('ElementCount', len(sb.get('Elements', []))):,}"
                                                " elements on Source: over the member limit, not compared"))
        res.plus, res.minus = line_counts(text_form(src), text_form(tgt))
        return res
    res.plus, res.minus = line_counts(text_form(src), text_form(tgt))
    return res


def _same(ref: Ref, a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Equal apart from case-and-space differences TM1 ignores in names."""
    if ref.type == "cube":
        return [d.lower().replace(" ", "") for d in a.get("Dimensions", [])] == \
            [d.lower().replace(" ", "") for d in b.get("Dimensions", [])]
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def v12_issue_hits(ref: Ref, src: dict[str, Any] | None) -> list[tuple[known_issues.KnownIssue, list[str]]]:
    """Known v11-to-v12 issues (Settings) this item runs into, each with where it was found: functions its TI
    calls (by section and line), or a cube or dimension that does not exist on v12 (a cube's rules and views
    count as the cube; a subset as its dimension)."""
    if ref.type == "process":
        b = (src or {}).get("body") or {}
        return known_issues.function_uses({TI_SECTION_NAMES[t]: b.get(t) or "" for t in PROC_TABS})
    if ref.type in ("cube", "rules", "view"):
        return [(i, []) for i in known_issues.object_hits("cube", ref.parts[0])]
    if ref.type in ("dim", "subset"):
        return [(i, []) for i in known_issues.object_hits("dimension", ref.parts[0])]
    return []


def _v12_issues(ref: Ref, src: dict[str, Any], res: Result) -> None:
    """One warning finding per issue, so the Excel export lists each one. A missing cube or dimension with
    action block stops the deploy; TI functions never do (the process migrates, with its warnings)."""
    hits = v12_issue_hits(ref, src)
    blocked = False
    for i, where in hits:
        note = f": {i.note}" if i.note else ""
        if i.type == "function":
            n = len(where)
            res.findings.append(Finding("warning", f"v12: {i.name} is not supported on v12 ({n} use{'s' if n != 1 else ''}: "
                                                   f"{', '.join(where)}){note}"))
        elif i.action == "block":
            blocked = True
            res.findings.insert(0, Finding("warning", f"v12: {i.type} {i.name} does not exist on v12, not deployed{note}"))
        else:
            res.findings.append(Finding("warning", f"v12: check {i.type} {i.name} before deploying{note}"))
    if blocked and res.action not in ("", "Skip"):
        res.action = NOT_ON_V12


def _warnings(ref: Ref, src: dict[str, Any], target_version: str) -> list[Finding]:
    out: list[Finding] = []
    b = src["body"]
    if ref.type == "process":
        code = "\n".join(b.get(t) or "" for t in PROC_TABS)
        if is_v12(target_version):
            if DRIVE_PATH.search(code):
                out.append(Finding("warning", "Absolute file path; v12 has no local drives"))
        if (b.get("DataSource") or {}).get("Type", "").upper() == "ODBC":
            out.append(Finding("warning", "ODBC data source: its password cannot be moved and must be set on Target"))
    if ref.type == "chore" and b.get("Active"):
        out.append(Finding("info", "Active on Source; Phase 2 deploys chores inactive"))
    if ref.type == "dim":
        big = {h: hb["Truncated"] for h, hb in b.get("Hierarchies", {}).items() if "Truncated" in hb}
        if big:
            out.append(Finding("info", "Over the member limit, counted only: "
                               + ", ".join(f"{h} ({n:,})" for h, n in big.items())))
    return out
