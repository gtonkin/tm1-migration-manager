"""Read TM1 objects into one canonical shape each, for the disk cache, dependency analysis, compare and packages.

Every object is a dict:
    {"ref": "<key>", "body": {...}, "meta": {...}, "text": "..."}   (text only for rules and processes)

`body` is what compare and deploy look at. It leaves out what changes without anyone editing the object
(timestamps, OData annotations, UI layout data, encrypted passwords). `meta` holds the server's Last... timestamps
where TM1 offers them, plus `retrieved_at` (when this app read it).
"""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from ..core.redact import MASK
from .client import Tm1Client, Tm1Error, k
from .objects import Ref

ELEMENT_CAP = 250_000  # hierarchies larger than this are counted, not read (as in TM1 Health Check)
ENTITY_FOR_TYPE = {"cube": "Cube", "dim": "Dimension", "process": "Process", "chore": "Chore", "view": "View",
                   "subset": "Subset"}
COLLECTION = {"cube": "Cubes", "dim": "Dimensions", "process": "Processes", "chore": "Chores"}
PROC_TABS = ("PrologProcedure", "MetadataProcedure", "DataProcedure", "EpilogProcedure")
TI_SECTION_NAMES = {"PrologProcedure": "Prolog", "MetadataProcedure": "Metadata", "DataProcedure": "Data",
                    "EpilogProcedure": "Epilog"}


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def norm_text(s: str | None) -> str:
    """Line endings to LF and trailing spaces removed, so a CRLF copy of the same code compares equal."""
    if not s:
        return ""
    lines = s.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).rstrip("\n")


def _strip_odata(d: Any) -> Any:
    if isinstance(d, dict):
        return {key: _strip_odata(v) for key, v in d.items() if "@odata" not in key}
    if isinstance(d, list):
        return [_strip_odata(v) for v in d]
    return d


# ---------------------------------------------------------------------------- server capabilities
async def timestamp_properties(c: Tm1Client) -> dict[str, list[str]]:
    """Which entity types have Last... properties on this server, read from $metadata. For example
    {"cube": ["LastSchemaUpdate", "LastDataUpdate"]} on v11. Empty if $metadata cannot be read."""
    try:
        res = await c.s.request("GET", c.url("$metadata"), headers={"Accept": "application/xml"})
        if res.status >= 400:
            return {}
        xml = res.response.text
    except Exception:
        return {}
    return parse_timestamp_properties(xml)


def parse_timestamp_properties(xml: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for t, entity in ENTITY_FOR_TYPE.items():
        m = re.search(rf'<EntityType\s+Name="{entity}"[^>]*>(.*?)</EntityType>', xml, re.S)
        if not m:
            continue
        props = re.findall(r'<Property\s+Name="(Last\w*)"', m.group(1))
        if props:
            out[t] = props
    return out


# ---------------------------------------------------------------------------- names
async def list_names(c: Tm1Client, ts: dict[str, list[str]]) -> dict[str, list[dict[str, Any]]]:
    """Names of cubes, dimensions, processes and chores, with their Last... timestamps where offered.
    Returns {"cube": [{"name": "Sales", "meta": {"LastSchemaUpdate": ...}}, ...], ...}."""
    out: dict[str, list[dict[str, Any]]] = {}
    for t, coll in COLLECTION.items():
        props = ts.get(t, [])
        rows = None
        if props:
            try:
                rows = await c.get_list(f"{coll}?$select=Name,{','.join(props)}")
            except Tm1Error as exc:
                if exc.status != 400:
                    raise
        if rows is None:
            rows = await c.get_list(f"{coll}?$select=Name")
        out[t] = [{"name": r["Name"], "meta": {p: r.get(p) for p in props if r.get(p)}} for r in rows]
    return out


async def list_rules_cubes(c: Tm1Client) -> list[str]:
    """Names of the cubes that have rules. Asks TM1 to filter; where it cannot, reads the rules and checks."""
    try:
        rows = await c.get_list("Cubes?$select=Name&$filter=Rules ne null and Rules ne ''")
        return [r["Name"] for r in rows]
    except Tm1Error as exc:
        if exc.status not in (400, 501):
            raise
    rows = await c.get_list("Cubes?$select=Name,Rules")
    return [r["Name"] for r in rows if (r.get("Rules") or "").strip()]


async def list_views(c: Tm1Client, cube: str) -> list[str]:
    return [v["Name"] for v in await c.get_list(f"Cubes('{k(cube)}')/Views?$select=Name")]


# ---------------------------------------------------------------------------- full objects
async def read_cube(c: Tm1Client, name: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The cube (dimensions in order) and, if it has any, its rules as a separate object."""
    raw = await c.get_json(f"Cubes('{k(name)}')?$expand=Dimensions($select=Name)")
    dims = [d["Name"] for d in raw.get("Dimensions", [])]
    meta = {key: raw[key] for key in raw if key.startswith("Last") and raw[key]}
    meta["retrieved_at"] = now_iso()
    cube = {"ref": Ref.cube(name).key, "body": {"Name": raw.get("Name", name), "Dimensions": dims}, "meta": meta}
    rules_text = norm_text(raw.get("Rules"))
    rules = None
    if rules_text.strip():
        rules = {"ref": Ref.rules(name).key, "body": {"Cube": name, "Rules": rules_text},
                 "meta": dict(meta), "text": rules_text}
    return cube, rules


async def read_dimension(c: Tm1Client, name: str, *, max_members: int = ELEMENT_CAP,
                         progress: Callable[[str], Awaitable[None] | None] | None = None
                         ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The dimension with every hierarchy's elements, edges, attribute definitions and attribute values.
    A hierarchy with more than max_members elements is only counted ("Truncated"), so large dimensions such
    as Customer or Product do not time out. Subsets are read separately (read_subsets / read_subset).
    Returns (dimension, []); the empty list is kept for callers that expect subsets."""
    hier_names = [h["Name"] for h in await c.get_list(f"Dimensions('{k(name)}')/Hierarchies?$select=Name")]
    hiers: dict[str, Any] = {}
    stamp = now_iso()
    for h in hier_names:
        if h.lower() == "leaves":
            continue
        if progress:
            r = progress(f"{name}:{h}")
            if r is not None:
                await r
        count = await c.element_count(name, h)
        attrs = await c.element_attributes(name, h)
        attr_defs = {a["Name"]: a.get("Type", "") for a in attrs}
        body: dict[str, Any] = {"Attributes": attr_defs}
        if count > max_members:
            body["Truncated"] = count
        else:
            els = await c.elements(name, h, aliases=list(attr_defs))
            body["Elements"] = {e["Name"]: e.get("Type", "") for e in els}
            values: dict[str, dict[str, Any]] = {}
            for e in els:
                a = e.get("Attributes") or {}
                vals = {key: v for key, v in a.items() if key in attr_defs and v not in (None, "", 0)}
                if vals:
                    values[e["Name"]] = vals
            body["AttributeValues"] = values
            edges = await c.edges(name, h)
            body["Edges"] = {f"{e['ParentName']}\t{e['ComponentName']}": e.get("Weight", 1) for e in edges}
        hiers[h] = body
    dim = {"ref": Ref.dim(name).key, "body": {"Name": name, "Hierarchies": hiers},
           "meta": {"retrieved_at": stamp, "member_limit": max_members}}
    return dim, []


async def read_subsets(c: Tm1Client, name: str) -> list[dict[str, Any]]:
    """The public subsets of a dimension (every hierarchy but Leaves): names and MDX only. Static subsets'
    element lists are NOT read here (on large dimensions they make answers too big); such entries carry
    meta.partial and are completed by read_subset when the subset itself is compared."""
    stamp = now_iso()
    out: list[dict[str, Any]] = []
    for h in await c.get_list(f"Dimensions('{k(name)}')/Hierarchies?$select=Name"):
        if h["Name"].lower() == "leaves":
            continue
        base = f"Dimensions('{k(name)}')/Hierarchies('{k(h['Name'])}')/Subsets?$select=Name,Expression"
        for s in await c.get_list(base):
            sb = {"Dimension": name, "Hierarchy": h["Name"], "Name": s["Name"], "Expression": s.get("Expression") or None}
            meta: dict[str, Any] = {"retrieved_at": stamp}
            if not sb["Expression"]:
                meta["partial"] = True
            out.append({"ref": Ref.subset(name, h["Name"], s["Name"]).key, "body": sb, "meta": meta})
    return out


async def read_subset(c: Tm1Client, dim: str, hier: str, name: str, *, max_members: int = ELEMENT_CAP
                      ) -> dict[str, Any]:
    """One subset in full. A static subset's elements are listed, unless there are more than max_members:
    then only the count is kept ("ElementCount") and it is not compared element by element."""
    base = f"Dimensions('{k(dim)}')/Hierarchies('{k(hier)}')/Subsets('{k(name)}')"
    raw = await c.get_json(f"{base}?$select=Name,Expression")
    sb: dict[str, Any] = {"Dimension": dim, "Hierarchy": hier, "Name": raw.get("Name", name),
                          "Expression": raw.get("Expression") or None}
    if not sb["Expression"]:
        try:
            count = int(await c.get_text(f"{base}/Elements/$count"))
        except (Tm1Error, ValueError):
            count = -1  # $count not offered: read the list
        if count > max_members:
            sb["ElementCount"] = count
        else:
            sb["Elements"] = [e["Name"] for e in await c.get_list(f"{base}/Elements?$select=Name")]
    return {"ref": Ref.subset(dim, hier, name).key, "body": sb,
            "meta": {"retrieved_at": now_iso(), "member_limit": max_members}}


async def read_views(c: Tm1Client, cube: str) -> list[dict[str, Any]]:
    """Every public view of a cube, native or MDX, in one call."""
    stamp = now_iso()
    return [view_object(cube, raw, stamp) for raw in await c.views(cube)]


def view_object(cube: str, raw: dict[str, Any], stamp: str) -> dict[str, Any]:
    typ = raw.get("@odata.type", "")
    body: dict[str, Any] = {"Cube": cube, "Name": raw.get("Name", "")}
    if "MDX" in typ or "MDX" in raw:
        body["Type"] = "MDX"
        body["MDX"] = norm_text(raw.get("MDX"))
    else:
        body["Type"] = "Native"
        for axis in ("Columns", "Rows", "Titles"):
            body[axis] = [_axis(a) for a in raw.get(axis) or []]
        for key in ("SuppressEmptyColumns", "SuppressEmptyRows", "FormatString"):
            if key in raw:
                body[key] = raw[key]
    return {"ref": Ref.view(cube, body["Name"]).key, "body": body, "meta": {"retrieved_at": stamp}}


def _axis(a: dict[str, Any]) -> dict[str, Any]:
    sub = a.get("Subset") or {}
    hier = sub.get("Hierarchy") or {}
    dim = (hier.get("Dimension") or {}).get("Name") or hier.get("Name", "")
    out = {"Dimension": dim, "Hierarchy": hier.get("Name", dim), "Subset": sub.get("Name") or None,
           "Expression": sub.get("Expression") or None}
    if "Selected" in a and isinstance(a["Selected"], dict):
        out["Selected"] = a["Selected"].get("Name")
    return out


def process_object(raw: dict[str, Any], stamp: str | None = None) -> dict[str, Any]:
    name = raw["Name"]
    body: dict[str, Any] = {"Name": name}
    for tab in PROC_TABS:
        body[tab] = norm_text(raw.get(tab))
    ds = dict(_strip_odata(raw.get("DataSource") or {}))
    for key in list(ds):
        if "password" in key.lower():
            ds.pop(key)  # encrypted per server and different on every read: never compared or kept
    body["DataSource"] = ds
    body["Parameters"] = [_strip_odata(p) for p in raw.get("Parameters") or []]
    body["Variables"] = [{key: v for key, v in _strip_odata(x).items() if key in ("Name", "Type", "Position",
                                                                              "StartByte", "EndByte")}
                         for x in raw.get("Variables") or []]
    if "HasSecurityAccess" in raw:
        body["HasSecurityAccess"] = raw["HasSecurityAccess"]
    meta = {key: raw[key] for key in raw if key.startswith("Last") and raw[key]}
    meta["retrieved_at"] = stamp or now_iso()
    return {"ref": Ref.process(name).key, "body": body, "meta": meta, "text": ti_text(body)}


def ti_text(body: dict[str, Any]) -> str:
    """The process as one readable .ti-style text: each tab under a #SECTION header."""
    parts = []
    for tab in PROC_TABS:
        parts.append(f"#SECTION {TI_SECTION_NAMES[tab]}\n{body.get(tab) or ''}")
    return "\n\n".join(parts) + "\n"


async def read_process(c: Tm1Client, name: str) -> dict[str, Any]:
    return process_object(await c.get_json(f"Processes('{k(name)}')"))


async def read_all_processes(c: Tm1Client) -> list[dict[str, Any]]:
    """Every process with its code in one paged call (for the reverse lookup index)."""
    stamp = now_iso()
    try:
        rows = await c.get_list("Processes")
    except Tm1Error as exc:
        if exc.status != 400:
            raise
        rows = await c.get_list("Processes?$select=Name,PrologProcedure,MetadataProcedure,DataProcedure,"
                                "EpilogProcedure,DataSource,Parameters,Variables")
    return [process_object(r, stamp) for r in rows]


async def read_chore(c: Tm1Client, name: str) -> dict[str, Any]:
    raw = await c.get_json(f"Chores('{k(name)}')?$expand=Tasks($expand=Process($select=Name))")
    body = {key: raw.get(key) for key in ("Name", "StartTime", "DSTSensitive", "Active", "ExecutionMode", "Frequency")
            if key in raw}
    body["Tasks"] = [{"Process": (t.get("Process") or {}).get("Name"),
                      "Parameters": _strip_odata(t.get("Parameters") or [])} for t in raw.get("Tasks") or []]
    meta = {key: raw[key] for key in raw if key.startswith("Last") and raw[key]}
    meta["retrieved_at"] = now_iso()
    return {"ref": Ref.chore(name).key, "body": body, "meta": meta}


async def cell_value(c: Tm1Client, cube: str, dims: list[str], coords: list[str]) -> Any:
    """One cell, read with a small MDX query (used to resolve CellGetS config lookups when asked)."""
    if len(dims) != len(coords) or not dims:
        raise ValueError("coordinates do not match the cube's dimensions")

    def member(d: str, e: str) -> str:
        esc = lambda s: s.replace("]", "]]")  # noqa: E731
        return f"[{esc(d)}].[{esc(d)}].[{esc(e)}]"

    cols = "{" + member(dims[0], coords[0]) + "}"
    where = ",".join(member(d, e) for d, e in zip(dims[1:], coords[1:], strict=False))
    mdx = f"SELECT {cols} ON 0 FROM [{cube.replace(']', ']]')}]" + (f" WHERE ({where})" if where else "")
    cells = await c.mdx(mdx)
    return cells[0].value if cells else None


async def string_cells(c: Tm1Client, cube: str, dims: list[str], *, limit: int = 5000) -> list[str]:
    """Distinct non-empty string values in a (small, control) cube, such as the drill names in }CubeDrill_."""
    if not dims:
        return []
    esc = lambda s: s.replace("]", "]]")  # noqa: E731
    sets = [f"{{[{esc(d)}].[{esc(d)}].Members}}" for d in dims]
    rows = " * ".join(sets[:-1]) if len(sets) > 1 else None
    mdx = f"SELECT NON EMPTY {sets[-1]} ON 0" + (f", NON EMPTY {rows} ON 1" if rows else "") + \
        f" FROM [{esc(cube)}]"
    out: list[str] = []
    for cell in await c.mdx(mdx):
        v = cell.value
        if isinstance(v, str) and v.strip() and v not in out:
            out.append(v.strip())
            if len(out) >= limit:
                break
    return out


def redacted(d: dict[str, Any]) -> dict[str, Any]:
    """A copy safe to show: any key with 'password' in it is masked."""
    out = {}
    for key, v in d.items():
        out[key] = MASK if "password" in key.lower() and v else v
    return out
