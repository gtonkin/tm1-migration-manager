"""Known v11 to v12 migration issues: TI functions, cubes and dimensions that do not exist on TM1 v12
(Planning Analytics Engine). Edited on the Settings page; one issue per line:

    type | name | action | note

type    function (a TI function used in a process), cube (also covers its rules and views) or dimension
name    the TI function or object name; * matches anything (for example }Stats*); case and spaces are ignored
action  block (the item is not deployed and shows a warning) or warn (deployed, with a warning).
        Functions always warn (George, 2026-12-16): a process still migrates, and every use is logged as a
        finding with its section and line, so the export lists them.
note    shown to the person in Findings

Sources for the defaults: linti rule C510, which takes its names from IBM's Planning Analytics 3.1 deprecated
features list (github.com/deutschebahn/linti), and v12 migration notes from Octane Solutions and ACGI.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass

TYPES = ("function", "cube", "dimension")
ACTIONS = ("block", "warn")


@dataclass(frozen=True)
class KnownIssue:
    type: str
    name: str
    action: str = "block"
    note: str = ""

    def line(self) -> str:
        return " | ".join([self.type, self.name, self.action, self.note]).rstrip(" |")

    def matches(self, name: str) -> bool:
        return fnmatch.fnmatchcase(_norm(name), _norm(self.name))


def _norm(s: str) -> str:
    return (s or "").lower().replace(" ", "")


_F = "not available on v12"
_FUNCS: list[tuple[str, str]] = [
    ("ExecuteCommand", "no operating system access on v12; use ExecuteHttpRequest or a scheduled job outside TM1"),
    ("ExecuteJavaN", "Java extensions are not available on v12"),
    ("ExecuteJavaS", "Java extensions are not available on v12"),
    ("SaveDataAll", "v12 persists data itself; remove the call"),
    ("CubeSaveData", "v12 persists data itself; remove the call"),
    ("CubeUnload", "v12 has no cube unload (no demand load)"),
    ("CubeSetLogChanges", "v12 always logs; remove the call"),
    ("CubeGetLogChanges", "v12 always logs"),
    ("ServerShutdown", _F),
    ("LockOn", _F), ("LockOff", _F),
    ("EnableBulkLoadMode", _F), ("DisableBulkLoadMode", _F),
    ("BatchUpdateStart", _F), ("BatchUpdateFinish", _F), ("BatchUpdateFinishWait", _F),
    ("EnableBatchCellIncrement", _F), ("BatchCellIncrement", _F),
    ("CubeDataReservationAcquire", _F), ("CubeDataReservationGet", _F),
    ("CubeDataReservationGetConflicts", _F), ("CubeDataReservationRelease", _F),
    ("CubeDataReservationReleaseAll", _F),
    ("CubeSetConnParams", _F), ("AddInfoCubeRestriction", _F),
    ("CreateHierarchyByAttribute", _F), ("RefreshMDXHierarchy", _F),
    ("SetChoreVerboseMessages", _F),
    ("SetOdbcUnicodeInterface", _F),
    ("SwapAliasWithPrincipalName", _F),
    ("AllowExternalRequests", _F), ("AssignClientPassword", "v12 uses IBM identity, not TM1 passwords"),
    ("AssociateCAMIDToGroup", "no CAM security on v12"), ("RemoveCAMIDAssociation", "no CAM security on v12"),
    ("RemoveCAMIDAssociationFromGroup", "no CAM security on v12"),
    ("CGAddPromptValues", "no Cognos prompt support on v12"), ("CGPromptGetNextMember", "no Cognos prompt support"),
    ("CGPromptSize", "no Cognos prompt support on v12"),
]

DEFAULTS: list[KnownIssue] = (
    [KnownIssue("function", n, "warn", note) for n, note in _FUNCS]
    + [
        KnownIssue("function", "ODBCOutput", "warn", "works only through the v12 ODBC connector; set it up on Target"),
        KnownIssue("function", "ODBCOpen", "warn", "works only through the v12 ODBC connector; set it up on Target"),
        KnownIssue("cube", "}CubeProperties", "block", "control cube that does not exist on v12"),
        KnownIssue("cube", "}Stats*", "block", "performance monitor cubes do not exist on v12"),
    ]
)


def default_lines() -> list[str]:
    return [i.line() for i in DEFAULTS]


def parse(lines: list[str]) -> tuple[list[KnownIssue], list[str]]:
    """Read the Settings lines. Returns the issues and a message per line that could not be read."""
    out: list[KnownIssue] = []
    bad: list[str] = []
    for n, raw in enumerate(lines, 1):
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        parts = [p.strip() for p in s.split("|")]
        typ = parts[0].lower()
        if typ in ("dim", "dimensions"):
            typ = "dimension"
        if typ in ("functions", "ti"):
            typ = "function"
        if typ == "cubes":
            typ = "cube"
        if typ not in TYPES or len(parts) < 2 or not parts[1]:
            bad.append(f"line {n}: '{s}' (start with function, cube or dimension, then | and a name)")
            continue
        act = (parts[2].lower() if len(parts) > 2 and parts[2] else "block")
        if act not in ACTIONS:
            bad.append(f"line {n}: action '{parts[2]}' is not block or warn")
            continue
        out.append(KnownIssue(typ, parts[1], act, " | ".join(parts[3:]).strip()))
    return out, bad


_active: list[KnownIssue] = list(DEFAULTS)


def set_active(lines: list[str] | None) -> None:
    global _active
    _active = list(DEFAULTS) if lines is None else parse(lines)[0]


def active() -> list[KnownIssue]:
    return _active


def _strip_comments(code: str) -> str:
    return "\n".join(ln for ln in code.splitlines() if not ln.lstrip().startswith("#"))


def _call(name: str) -> re.Pattern[str]:
    """A call of a TI function: Name( ... ) or, for a function without arguments, Name; on its own."""
    pat = re.escape(name).replace(r"\*", r"\w*")
    return re.compile(rf"(?<![\w.']){pat}\s*[(;]", re.I)


def function_hits(code: str, issues: list[KnownIssue] | None = None) -> list[KnownIssue]:
    """Known-issue functions called in TI code (comment lines ignored)."""
    body = _strip_comments(code)
    hits = []
    for i in issues if issues is not None else _active:
        if i.type != "function":
            continue
        if _call(i.name).search(body):
            hits.append(i)
    return hits


def function_uses(sections: dict[str, str], issues: list[KnownIssue] | None = None) -> list[tuple[KnownIssue, list[str]]]:
    """Each known-issue function called in a process, with where: ["Prolog line 12", "Data line 3"]."""
    out = []
    for i in issues if issues is not None else _active:
        if i.type != "function":
            continue
        pat = _call(i.name)
        where = [f"{sec} line {n}" for sec, code in sections.items()
                 for n, ln in enumerate((code or "").splitlines(), 1)
                 if not ln.lstrip().startswith("#") and pat.search(ln)]
        if where:
            out.append((i, where))
    return out


def object_hits(kind: str, name: str, issues: list[KnownIssue] | None = None) -> list[KnownIssue]:
    return [i for i in (issues if issues is not None else _active) if i.type == kind and i.matches(name)]
