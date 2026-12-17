"""Deploy a package to its Target: a plan built from the package's frozen copies and a fresh read of the Target,
shown as a dry run, then sent call by call.

George's rules (2026-12-16):
- Dimensions never lose members. Only Source-only members, parent links, attribute definitions and (with the
  switch on) attribute values are written; nothing is deleted or moved. No PATCH of a hierarchy's element list.
- Cubes: only new cubes are created. An existing cube is skipped when the same, blocked when its structure changed.
- Rules, processes, views and subsets: added or overwritten. A view whose type changed (Native/MDX) is deleted
  and created again; a subset whose type changed is changed in place.
- Chores are deployed inactive.
- Processes with TI functions v12 lacks still deploy, with their warnings; cubes and dimensions on the known
  v11-to-v12 issues list (action block) do not.
- Writes only to connections marked Allow deploy. SaveDataAll is never called.

Order: dimensions (new dimension, hierarchies, members, links, attributes, values), subsets, cubes, views,
processes, rules, chores. A failed step skips the later steps that need it.
Data copy (cube cells) is not part of this version.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..compare import engine
from ..compare.requires import made_by_tm1, requirements
from ..compare.workflow import fetch_group
from ..core.errors import describe_error
from ..inventory.cache import atomic_write
from ..rules import parser as rules_parser
from ..tm1 import reader
from ..tm1.client import Tm1Client, Tm1Error, k
from ..tm1.objects import TYPE_ORDER, Ref, rel_path, sort_key
from ..tm1.reader import PROC_TABS

log = logging.getLogger("tm1_migration.deploy")

# One POST carries many objects: TM1 accepts a JSON array on .../Elements, .../Edges and .../ElementAttributes,
# and on Cubes('c')/tm1.Update (as TM1py's add_elements, add_edges, add_element_attributes and write_values do).
# TM1 documents no limit; these sizes keep each request well under a megabyte.
MEMBER_CHUNK = 5000   # members or parent links per call
ATTR_CHUNK = 2000     # attribute value updates per tm1.Update call


def q(name: str) -> str:
    """A name inside an @odata.bind string (JSON body): quotes doubled, no percent-encoding."""
    return name.replace("'", "''")


def _nk(name: str) -> str:
    return (name or "").lower().replace(" ", "")


def _crlf(text: str | None) -> str:
    return (text or "").replace("\r\n", "\n").replace("\n", "\r\n")


@dataclass
class Options:
    insert_members: bool = True    # add Source-only members and their parent links
    attr_values: bool = True       # write attribute values (overwrite, George 2026-12-16)


@dataclass
class Step:
    item: str                      # package item key
    what: str                      # what a person reads in the plan
    method: str
    path: str
    body: Any = None
    needs: list[str] = field(default_factory=list)   # item keys (or groups) that must not have failed
    group: str = ""                # what fails with this step: the item (default) or a part, e.g. "<item>#attrs"
    ok_if_exists: bool = False     # an "already exists" answer counts as done
    ok_if_missing: bool = False    # a 404 counts as done (deactivating or deleting something already gone)
    one_by_one: bool = False       # a batch (list body): if TM1 refuses it, send each entry alone instead
    on_exists: list[dict[str, Any]] = field(default_factory=list)  # a create TM1 says exists: these calls instead
    exists_note: str = ""          # or, with no on_exists, why "already exists" is fine (left as it is)
    split: bool = False            # cell updates: if TM1 refuses the batch, halve it until the bad cells are found
    at: str = ""                   # audit: when the call was sent (UTC, ...Z)
    ms: int = 0                    # audit: how long it took
    code: int = 0                  # audit: HTTP status TM1 answered
    status: str = "planned"        # planned, done, failed, skipped
    detail: str = ""


@dataclass
class ItemPlan:
    item: str
    label: str
    action: str
    status: str                    # deploy, skip, failed, done
    reason: str = ""
    findings: list[str] = field(default_factory=list)
    result: dict[str, Any] = field(default_factory=dict)   # the fresh compare (written back to the package)


@dataclass
class Plan:
    package: str
    target: str
    version: str
    run_id: str = ""
    source: str = ""
    user: str = ""                 # who ran it: Windows user and the TM1 user of the Target session
    started: str = ""
    finished: str = ""
    cancelled: bool = False
    items: list[ItemPlan] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    backup: dict[str, Any] = field(default_factory=dict)   # item key -> Target object before the deploy

    @property
    def to_deploy(self) -> list[ItemPlan]:
        return [i for i in self.items if i.status == "deploy"]

    def item(self, key: str) -> ItemPlan | None:
        return next((i for i in self.items if i.item == key), None)

    def as_dict(self) -> dict[str, Any]:
        return {"package": self.package, "target": self.target, "version": self.version, "run_id": self.run_id,
                "source": self.source, "user": self.user, "started": self.started, "finished": self.finished,
                "cancelled": self.cancelled,
                "items": [asdict(i) for i in self.items], "steps": [asdict(s) for s in self.steps]}


# ---------------------------------------------------------------------------- plan
async def build_plan(pkg: Any, store: Any, client: Tm1Client, tgt_inv: Any, opts: Options, *,
                     target_name: str, progress: Callable[[str], None] | None = None,
                     source: Tm1Client | None = None, only: set[str] | None = None,
                     cancelled: Callable[[], bool] | None = None) -> Plan:
    """Read the Target fresh, compare each item again, and list every call a deploy would make. Reads only.
    A dimension the package holds only counts for (over the member limit) is read in full from `source`.
    `only`: the ticked item keys; the rest of the package is left out."""
    version = tgt_inv.version or ""
    plan = Plan(package=pkg.name, target=target_name, version=version)
    by_key = {i.ref: i for i in pkg.items}
    by_lower = {i.ref.lower(): i for i in pkg.items}
    keys = set(by_key)  # every package item: a "needs" link only matters if that item is deployed too
    chosen = [i for i in pkg.items if only is None or i.ref in only]
    refreshed: set[str] = set()
    steps_of: dict[str, list[Step]] = {}
    srcs: dict[str, dict[str, Any]] = {}

    async def plan_item(it: Any, n: int, total: int) -> ItemPlan:
        if cancelled is not None and cancelled():
            raise PlanCancelled(f"Cancelled after checking {n - 1} of {total} item(s); nothing was written")
        ref = it.r
        if progress:
            progress(f"Checking {n} of {total}: {ref.label}")
        src = store.frozen(pkg, it.ref)
        if src is None:
            return ItemPlan(it.ref, ref.label, "", "skip", "The package has no saved copy of it")
        srcs[it.ref] = src
        group = fetch_group(ref)  # each subset alone: a stale "missing" must never turn an overwrite into a create
        try:
            tgt = await tgt_inv.get(ref, fresh=group not in refreshed)
            refreshed.add(group)
        except Exception as exc:
            return ItemPlan(it.ref, ref.label, "", "skip", "Could not read it on the Target: "
                            + describe_error(exc).splitlines()[0])
        res = engine.compare(ref, src, tgt, target_version=version)
        ip = ItemPlan(it.ref, ref.label, res.action, "deploy", findings=[f.text for f in res.findings],
                      result=res.as_dict())
        if res.action in ("", "Skip", "Blocked", engine.NOT_ON_V12):
            ip.status = "skip"
            ip.reason = {"Skip": "Same on the Target" if res.status == "Same" else res.status,
                         "Blocked": "An existing cube is never recreated",
                         engine.NOT_ON_V12: "Known v11-to-v12 issue (Settings)"}.get(
                res.action, res.summary or res.status)
            return ip
        if tgt is not None:
            plan.backup[it.ref] = tgt
        if ref.type == "dim" and source is not None and any(
                "Truncated" in hb for hb in (src["body"].get("Hierarchies") or {}).values()):
            if progress:
                progress(f"Reading all members of {ref.label} from Source (over the member limit in the package)")
            try:
                src = (await reader.read_dimension(source, ref.parts[0], max_members=reader.ELEMENT_CAP))[0]
                ip.findings.append("Members read in full from Source when the plan was built (the package holds "
                                   "only counts, as the dimension is over the member limit)")
            except Exception as exc:
                ip.findings.append("Could not read all members from Source: " + describe_error(exc).splitlines()[0])
        if ref.type == "view" and src["body"].get("Type") != "MDX":
            src = await _title_selections(ref, src, source, store, pkg, ip.findings)
        calc: set[str] = set()
        if ref.type == "dim" and opts.attr_values:
            calc = await _calculated_attrs(ref.parts[0], src, pkg, store, tgt_inv)
            if calc:
                ip.findings.append("Attribute values calculated by rules of }ElementAttributes_" + ref.parts[0]
                                   + " are not written (TM1 refuses them): " + ", ".join(sorted(calc)))
        try:
            steps = await _steps(ref, src, tgt, res.action, client, opts, keys, calc)
        except _Cannot as exc:
            ip.status, ip.reason = "skip", str(exc)
            return ip
        except Exception as exc:
            ip.status, ip.reason = "skip", "Could not plan it: " + describe_error(exc).splitlines()[0]
            return ip
        if not steps:
            ip.status, ip.reason = "skip", "Nothing to write"
            return ip
        steps_of[it.ref] = steps
        return ip

    items = sorted(chosen, key=lambda i: (TYPE_ORDER.get(i.r.type, 9), sort_key(i.r)))
    log.info("plan start: package %s to %s (TM1 %s), %d ticked item(s), insert members %s, attribute values %s",
             pkg.name, target_name, version, len(items), opts.insert_members, opts.attr_values)
    for n, it in enumerate(items, 1):
        plan.items.append(await plan_item(it, n, len(items)))

    # ---- what each deployed item needs on the Target (George, 2026-12-16). A need that is on the Source and in
    # the package but not ticked is added (mandatory); one that cannot be met stops the item, and the items
    # that need that item in turn.
    on_target: dict[str, bool] = {}

    async def exists_on_target(r: Ref) -> bool:
        key = r.key.lower()
        if key not in on_target:
            if r.type == "cube" and r.parts[0].startswith("}ElementAttributes_"):
                on_target[key] = await available(Ref.dim(r.parts[0][len("}ElementAttributes_"):]))
                return on_target[key]
            known = tgt_inv.exists(r)
            if known is None:  # subsets and views: ask the Target
                try:
                    known = await tgt_inv.get(r, fresh=fetch_group(r) not in refreshed) is not None
                    refreshed.add(fetch_group(r))
                except Exception:
                    known = False
            on_target[key] = bool(known)
        return on_target[key]

    async def available(r: Ref) -> bool:
        ip = plan.item(by_lower[r.key.lower()].ref) if r.key.lower() in by_lower else None
        if ip is not None and ip.status == "deploy":
            return True
        return await exists_on_target(r)

    changed = True
    while changed:
        changed = False
        for ip in list(plan.items):
            if ip.status != "deploy":
                continue
            ref = Ref.parse(ip.item)
            for need in requirements(ref, (srcs.get(ip.item) or {}).get("body")):
                if await available(need):
                    continue
                pit = by_lower.get(need.key.lower())
                mine = plan.item(pit.ref) if pit is not None else None
                if pit is not None and mine is None:  # in the package, not ticked: mandatory
                    added = await plan_item(pit, len(plan.items) + 1, len(plan.items) + 1)
                    added.findings.insert(0, f"Added to this deploy: {ref.label} needs it and it is not on the "
                                             "Target")
                    plan.items.append(added)
                    changed = True
                    if added.status == "deploy":
                        continue
                    mine = added
                what = f"{need.type_label} {need.label}"
                if made_by_tm1(need):
                    why = f"Needs {what}, which is not on the Target; TM1 makes it itself, so create it there first"
                elif mine is not None:
                    why = f"Needs {what}, which is not on the Target and is not being deployed ({mine.reason})"
                else:
                    why = (f"Needs {what}, which is not on the Target and not in the package: add it from the "
                           "Compare tab")
                ip.status, ip.reason = "skip", why
                steps_of.pop(ip.item, None)
                changed = True
                break

    order = {i.item: n for n, i in enumerate(sorted(
        plan.items, key=lambda i: (TYPE_ORDER.get(Ref.parse(i.item).type, 9), sort_key(Ref.parse(i.item)))))}
    plan.items.sort(key=lambda i: order[i.item])
    for ip in plan.items:
        if ip.status == "deploy":
            plan.steps += steps_of.get(ip.item, [])
        log.info("plan item %s: %s %s%s", ip.label, ip.action or "-", ip.status,
                 f" | {ip.reason[:300]}" if ip.reason else "")
        for f in ip.findings:
            log.debug("  finding: %s", f[:300])
    log.info("plan end: %d call(s) planned", sum(1 for s in plan.steps if s.method != "NOTE"))
    return plan


class PlanCancelled(Exception):
    """The person cancelled while the plan was being built (only reads had been made)."""


class _Cannot(Exception):
    """This item cannot be deployed by this version; the message says why."""


def _needs(keys: set[str], *refs: Ref) -> list[str]:
    return [r.key for r in refs if r.key in keys]


async def _calculated_attrs(d: str, src: dict[str, Any], pkg: Any, store: Any, tgt_inv: Any) -> set[str]:
    """Attributes of `d` whose values rules calculate, on the Target now or in the package's rules for
    }ElementAttributes_<d>. TM1 refuses a value written to a calculated cell (StringCellUpdateError), so these
    are left out of the value writes."""
    acube = f"}}ElementAttributes_{d}"
    texts = []
    rref = Ref.rules(acube)
    if any(i.ref.lower() == rref.key.lower() for i in pkg.items):
        fr = store.frozen(pkg, next(i.ref for i in pkg.items if i.ref.lower() == rref.key.lower()))
        texts.append(((fr or {}).get("body") or {}).get("Rules") or "")
    try:
        t = await tgt_inv.get(rref, fresh=True)
        texts.append(((t or {}).get("body") or {}).get("Rules") or "")
    except Exception as exc:
        log.info("Could not read rules of %s on the Target: %s", acube, describe_error(exc).splitlines()[0])
    names: dict[str, str] = {}
    for hb in (src["body"].get("Hierarchies") or {}).values():
        for a in hb.get("Attributes") or {}:
            names[_nk(a)] = a
    return calculated_attrs(texts, acube, names)


async def _title_selections(ref: Ref, src: dict[str, Any], source: Tm1Client | None, store: Any, pkg: Any,
                            findings: list[str]) -> dict[str, Any]:
    """TM1 refuses a native view whose title has no selected element ("Selected element was not specified on Title
    axis subset"). Copies made before the app read the selection lack it: take it from the Source's view, else
    the first element of the title subset (Source, else the package's static subset)."""
    titles = [t for t in src["body"].get("Titles") or [] if not t.get("Selected")]
    if not titles:
        return src
    src = json.loads(json.dumps(src))
    cube, name = ref.parts
    chosen: dict[str, str] = {}
    if source is not None:
        try:
            raw = await source.get_json(f"Cubes('{k(cube)}')/Views('{k(name)}')?$expand="
                                        "tm1.NativeView/Titles($expand=Subset($select=Name;$expand=Hierarchy("
                                        "$select=Name;$expand=Dimension($select=Name))),Selected($select=Name))")
            for t in raw.get("Titles") or []:
                h = ((t.get("Subset") or {}).get("Hierarchy") or {})
                d = (h.get("Dimension") or {}).get("Name") or h.get("Name")
                if d and isinstance(t.get("Selected"), dict) and t["Selected"].get("Name"):
                    chosen[_nk(d)] = t["Selected"]["Name"]
        except Exception as exc:
            log.info("could not read the title selections of %s on Source: %s", ref.label,
                     describe_error(exc).splitlines()[0])
    for t in src["body"].get("Titles") or []:
        if t.get("Selected"):
            continue
        d, h = t.get("Dimension") or "", t.get("Hierarchy") or t.get("Dimension") or ""
        how = "as on the Source"
        sel = chosen.get(_nk(d))
        if not sel and t.get("Subset") and source is not None:
            try:
                first = await source.get_list(f"Dimensions('{k(d)}')/Hierarchies('{k(h)}')/Subsets("
                                              f"'{k(t['Subset'])}')/Elements?$select=Name&$top=1")
                sel = first[0]["Name"] if first else None
                how = "the first element of the title subset (the Source's view has none)"
            except Exception as exc:
                log.info("could not read subset %s of %s on Source: %s", t["Subset"], d,
                         describe_error(exc).splitlines()[0])
        if not sel and t.get("Subset"):
            fr = store.frozen(pkg, Ref.subset(d, h, t["Subset"]).key) or {}
            elems = (fr.get("body") or {}).get("Elements") or []
            sel = elems[0] if elems else None
            how = "the first element of the package's copy of the title subset"
        if sel:
            t["Selected"] = sel
            findings.append(f"Title {d}: selected element {sel} ({how})")
        else:
            findings.append(f"Title {d}: no selected element could be found; TM1 may refuse the view")
    return src


def calculated_attrs(texts: list[str], acube: str, names: dict[str, str]) -> set[str]:
    """Attribute names (from `names`, keyed by _nk) that a rule statement's area covers. An area that names no
    attribute ([] or only elements of the dimension) covers every attribute."""
    out: set[str] = set()
    for text in texts:
        if not text.strip():
            continue
        for st in rules_parser.parse(text).rules:
            hit: set[str] = set()
            for item in st.area:
                if item.dim and _nk(item.dim) != _nk(acube):
                    continue
                hit |= {names[_nk(e)] for e in item.elements if _nk(e) in names}
            out |= hit or set(names.values())
    return out


async def _steps(ref: Ref, src: dict[str, Any], tgt: dict[str, Any] | None, action: str, c: Tm1Client,
                 opts: Options, keys: set[str], calc: set[str] | None = None) -> list[Step]:
    b = src["body"]
    kind = ref.type
    if kind == "dim":
        if ref.parts[0].lower().startswith("}elementattributes_"):
            raise _Cannot("Created by TM1 with the dimension's first attribute")
        return await _dim_steps(ref, b, tgt, c, opts, keys, calc or set())
    if kind == "subset":
        return _subset_steps(ref, b, tgt, action, keys)
    if kind == "cube":
        name = ref.parts[0]
        if name.startswith("}ElementAttributes_"):
            raise _Cannot("Created by TM1 with the dimension's first attribute")
        dims = [d for d in b.get("Dimensions", []) if d.lower() != "sandboxes"]
        return [Step(ref.key, f"Create cube {name} ({len(dims)} dimensions)", "POST", "Cubes",
                     {"Name": name, "Dimensions@odata.bind": [f"Dimensions('{q(d)}')" for d in dims]},
                     needs=_needs(keys, *(Ref.dim(d) for d in dims)),
                     exists_note="the cube already exists on the Target and is never recreated; left as it is")]
    if kind == "view":
        return _view_steps(ref, b, action, keys)
    if kind == "process":
        name = ref.parts[0]
        body = {"Name": name, **{t: _crlf(b.get(t)) for t in PROC_TABS},
                "DataSource": b.get("DataSource") or {"Type": "None"},
                "Parameters": b.get("Parameters") or [], "Variables": b.get("Variables") or []}
        if "HasSecurityAccess" in b:
            body["HasSecurityAccess"] = b["HasSecurityAccess"]
        path = f"Processes('{k(name)}')"
        out = [Step(ref.key, f"Create process {name}", "POST", "Processes", body,
                    on_exists=[{"method": "PATCH", "path": path, "body": body}])] if action == "Add" else \
            [Step(ref.key, f"Overwrite process {name}", "PATCH", path, body)]
        out.append(Step(ref.key, f"Compile process {name} (errors are listed, not fatal)", "POST",
                        f"{path}/tm1.Compile"))
        return out
    if kind == "rules":
        cube = ref.parts[0]
        return [Step(ref.key, f"{'Add' if action == 'Add' else 'Overwrite'} rules of {cube}", "PATCH",
                     f"Cubes('{k(cube)}')", {"Rules": _crlf(b.get("Rules"))}, needs=_needs(keys, Ref.cube(cube)))]
    if kind == "chore":
        return _chore_steps(ref, b, action, keys)
    raise _Cannot(f"{kind} items are not deployed")


async def _dim_steps(ref: Ref, b: dict[str, Any], tgt: dict[str, Any] | None, c: Tm1Client, opts: Options,
                     keys: set[str], calc: set[str] | None = None) -> list[Step]:
    d = ref.parts[0]
    dk = ref.key
    out: list[Step] = []
    tb = (tgt or {}).get("body") or {}
    t_hiers = {_nk(h): h for h in (tb.get("Hierarchies") or {})}
    if tgt is None:
        out.append(Step(dk, f"Create dimension {d}", "POST", "Dimensions", {"Name": d, "Hierarchies": [{"Name": d}]}))
    for h, hb in (b.get("Hierarchies") or {}).items():
        hpath = f"Dimensions('{k(d)}')/Hierarchies('{k(h)}')"
        existing = _nk(h) in t_hiers  # on the Target now (a new dimension's own hierarchy comes with it)
        if not existing and not (tgt is None and _nk(h) == _nk(d)):
            out.append(Step(dk, f"Create hierarchy {d}:{h}", "POST", f"Dimensions('{k(d)}')/Hierarchies",
                            {"Name": h}, ok_if_exists=True))
        if "Truncated" in hb:
            out.append(Step(dk, f"Members of {d}:{h} not deployed: {hb['Truncated']:,} members could not be read "
                                "from Source", "NOTE", ""))
            continue
        # what the Target has now, read in full whatever the member limit (names and links only)
        t_elems: set[str] = set()
        t_edges: set[tuple[str, str]] = set()
        if existing:
            t_elems = {_nk(e["Name"]) for e in await c.get_list(f"{hpath}/Elements?$select=Name")}
            t_edges = {(_nk(e["ParentName"]), _nk(e["ComponentName"])) for e in await c.edges(d, h)}
        if opts.insert_members:
            new = [{"Name": e, "Type": typ or "Numeric"} for e, typ in (hb.get("Elements") or {}).items()
                   if _nk(e) not in t_elems]
            out += _batches(dk, new, "member(s)", f"{d}:{h}", f"{hpath}/Elements",
                            lambda x: f"{x['Name']} ({x['Type']})")
            links = []
            for edge, w in (hb.get("Edges") or {}).items():
                parent, child = edge.split("\t", 1)
                if (_nk(parent), _nk(child)) not in t_edges:
                    links.append({"ParentName": parent, "ComponentName": child, "Weight": w})
            out += _batches(dk, links, "parent link(s)", f"{d}:{h}", f"{hpath}/Edges",
                            lambda x: f"{x['ComponentName']} under {x['ParentName']}")
        # attribute definitions after the members: TM1 refuses an attribute on an empty dimension ("Cannot
        # create element attribute for an empty dimension"). The first one creates }ElementAttributes_<dim>.
        # An attribute that fails only stops the attribute values, not the members.
        if _nk(h) == _nk(d):
            thb = (tb.get("Hierarchies") or {}).get(t_hiers.get(_nk(h), ""), {})
            t_attrs = {_nk(a) for a in (thb.get("Attributes") or {})}
            new_attrs = [{"Name": a, "Type": typ or "String"} for a, typ in (hb.get("Attributes") or {}).items()
                         if _nk(a) not in t_attrs]
            for s_ in _batches(dk, new_attrs, "attribute(s)", d, f"{hpath}/ElementAttributes",
                               lambda x: f"{x['Name']} ({x['Type']})"):
                s_.group = f"{dk}#attrs"
                out.append(s_)
            if opts.attr_values:
                out += _attr_value_steps(dk, d, hb, thb, calc or set())
    return out


def _batches(item: str, rows: list[dict[str, Any]], noun: str, where: str, path: str,
             show: Callable[[dict[str, Any]], str]) -> list[Step]:
    """One POST per MEMBER_CHUNK rows. If TM1 refuses a batch (for example one entry exists already), the run
    sends that batch's entries one at a time, so one bad entry does not stop the rest."""
    out = []
    chunks = [rows[i:i + MEMBER_CHUNK] for i in range(0, len(rows), MEMBER_CHUNK)]
    for n, chunk in enumerate(chunks, 1):
        names = ", ".join(show(x) for x in chunk[:5]) + (f" and {len(chunk) - 5:,} more" if len(chunk) > 5 else "")
        part = f" (batch {n} of {len(chunks)})" if len(chunks) > 1 else ""
        out.append(Step(item, f"Add {len(chunk):,} {noun} to {where}{part}: {names}", "POST", path, chunk,
                        ok_if_exists=True, one_by_one=True))
    return out


def _attr_value_steps(dk: str, d: str, hb: dict[str, Any], thb: dict[str, Any],
                      calc: set[str] | None = None) -> list[Step]:
    """Attribute values of the default hierarchy, written to }ElementAttributes_<dim>. Values the Target already
    has (when it was read within the member limit) are left out; aliases are written like any string."""
    t_vals = {_nk(e): {_nk(a): v for a, v in vals.items()} for e, vals in (thb.get("AttributeValues") or {}).items()}
    acube = f"}}ElementAttributes_{d}"
    skip = {_nk(a) for a in calc or ()}
    updates = []
    for e, vals in (hb.get("AttributeValues") or {}).items():
        for a, v in vals.items():
            if _nk(a) in skip:
                continue
            if engine._same_value(t_vals.get(_nk(e), {}).get(_nk(a)), v):
                continue
            updates.append({"Cells": [{"Tuple@odata.bind": [
                f"Dimensions('{q(d)}')/Hierarchies('{q(d)}')/Elements('{q(e)}')",
                f"Dimensions('{q(acube)}')/Hierarchies('{q(acube)}')/Elements('{q(a)}')"]}], "Value": v})
    return [Step(dk, f"Write {len(chunk)} attribute value(s) of {d}", "POST", f"Cubes('{k(acube)}')/tm1.Update",
                 chunk, needs=[f"{dk}#attrs"], group=f"{dk}#values", split=True) for chunk in (updates[i:i + ATTR_CHUNK] for i in range(0, len(updates), ATTR_CHUNK))]


def _elements_bind(d: str, h: str, names: list[str]) -> list[str]:
    return [f"Dimensions('{q(d)}')/Hierarchies('{q(h)}')/Elements('{q(e)}')" for e in names]


def _subset_steps(ref: Ref, b: dict[str, Any], tgt: dict[str, Any] | None, action: str, keys: set[str]) -> list[Step]:
    d, h, name = ref.parts
    if "ElementCount" in b:
        raise _Cannot(f"Static subset with {b['ElementCount']:,} members: over the member limit, so the package "
                      "holds only its count. Raise the limit in Settings and refresh it from Source")
    base = f"Dimensions('{k(d)}')/Hierarchies('{k(h)}')/Subsets"
    expr = b.get("Expression")
    needs = _needs(keys, Ref.dim(d))
    if action == "Add":
        body: dict[str, Any] = {"Name": name}
        if expr:
            body["Expression"] = expr
        else:
            body["Elements@odata.bind"] = _elements_bind(d, h, b.get("Elements") or [])
        one = f"{base}('{k(name)}')"
        instead = [{"method": "PATCH", "path": one, "body": {"Expression": expr}}] if expr else [
            {"method": "DELETE", "path": f"{one}/Elements/$ref", "body": None, "ok_if_missing": True},
            {"method": "PATCH", "path": one, "body": {"Elements@odata.bind": body["Elements@odata.bind"]}}]
        return [Step(ref.key, f"Create {'dynamic' if expr else 'static'} subset {d}:{h}:{name}", "POST", base, body,
                     needs=needs, on_exists=instead)]
    one = f"{base}('{k(name)}')"
    if expr:
        return [Step(ref.key, f"Set the MDX of subset {d}:{h}:{name}", "PATCH", one, {"Expression": expr}, needs=needs)]
    out = [Step(ref.key, f"Clear the members of subset {d}:{h}:{name}", "DELETE", f"{one}/Elements/$ref",
                needs=needs, ok_if_missing=True)]
    body = {"Elements@odata.bind": _elements_bind(d, h, b.get("Elements") or [])}
    if (tgt or {}).get("body", {}).get("Expression"):
        body = {"Expression": "", **body}  # dynamic on the Target: make it static
    out.append(Step(ref.key, f"Set the {len(body['Elements@odata.bind'])} member(s) of subset {d}:{h}:{name}",
                    "PATCH", one, body, needs=needs))
    return out


def _axis(a: dict[str, Any], title: bool) -> dict[str, Any]:
    d, h = a.get("Dimension") or "", a.get("Hierarchy") or a.get("Dimension") or ""
    hb = f"Dimensions('{q(d)}')/Hierarchies('{q(h)}')"
    out: dict[str, Any]
    if a.get("Subset"):
        out = {"Subset@odata.bind": f"{hb}/Subsets('{q(a['Subset'])}')"}
    elif a.get("Expression"):
        out = {"Subset": {"Hierarchy@odata.bind": hb, "Expression": a["Expression"]}}
    elif title and a.get("Selected"):
        out = {"Subset": {"Hierarchy@odata.bind": hb, "Elements@odata.bind": [f"{hb}/Elements('{q(a['Selected'])}')"]}}
    else:
        raise _Cannot(f"The view picks members of {d} by hand (an unnamed static selection), which the package "
                      "does not hold. Save that selection as a public subset on Source, or recreate the view")
    if title and a.get("Selected"):
        out["Selected@odata.bind"] = f"{hb}/Elements('{q(a['Selected'])}')"
    return out


def _view_steps(ref: Ref, b: dict[str, Any], action: str, keys: set[str]) -> list[Step]:
    cube, name = ref.parts
    if b.get("Type") == "MDX":
        body: dict[str, Any] = {"@odata.type": "#ibm.tm1.api.v1.MDXView", "Name": name, "MDX": b.get("MDX") or ""}
        subs: list[Ref] = []
    else:
        body = {"@odata.type": "#ibm.tm1.api.v1.NativeView", "Name": name}
        subs = []
        for axis in ("Columns", "Rows", "Titles"):
            body[axis] = [_axis(a, axis == "Titles") for a in b.get(axis) or []]
            subs += [Ref.subset(a["Dimension"], a.get("Hierarchy") or a["Dimension"], a["Subset"])
                     for a in b.get(axis) or [] if a.get("Subset")]
        for key in ("SuppressEmptyColumns", "SuppressEmptyRows", "FormatString"):
            if key in b:
                body[key] = b[key]
    needs = _needs(keys, Ref.cube(cube), *subs)
    coll = f"Cubes('{k(cube)}')/Views"
    one = f"{coll}('{k(name)}')"
    kind = b.get("Type", "Native")
    patch = {key: v for key, v in body.items() if key != "@odata.type"}
    if action == "Add":
        return [Step(ref.key, f"Create {kind} view {cube}:{name}", "POST", coll, body, needs=needs,
                     on_exists=[{"method": "PATCH", "path": one, "body": patch}])]
    if action == "Replace":
        return [Step(ref.key, f"Delete view {cube}:{name} (its type changed; created again next)", "DELETE", one,
                     needs=needs, ok_if_missing=True),
                Step(ref.key, f"Create {kind} view {cube}:{name}", "POST", coll, body, needs=needs)]
    return [Step(ref.key, f"Overwrite {kind} view {cube}:{name}", "PATCH", one, patch, needs=needs)]


def _chore_steps(ref: Ref, b: dict[str, Any], action: str, keys: set[str]) -> list[Step]:
    name = ref.parts[0]
    tasks = []
    procs = []
    for i, t in enumerate(b.get("Tasks") or []):
        if not t.get("Process"):
            continue
        procs.append(Ref.process(t["Process"]))
        tasks.append({"Step": i, "Process@odata.bind": f"Processes('{q(t['Process'])}')",
                      "Parameters": [{"Name": p.get("Name"), "Value": p.get("Value")} for p in t.get("Parameters") or []]})
    body = {key: b[key] for key in ("StartTime", "DSTSensitive", "ExecutionMode", "Frequency") if key in b}
    body = {"Name": name, **body, "Active": False, "Tasks": tasks}
    needs = _needs(keys, *procs)
    one = f"Chores('{k(name)}')"
    out = []
    if action != "Add":
        out += [Step(ref.key, f"Deactivate chore {name}", "POST", f"{one}/tm1.Deactivate", needs=needs,
                     ok_if_missing=True),
                Step(ref.key, f"Delete chore {name} (created again next, with the Source's tasks)", "DELETE", one,
                     needs=needs, ok_if_missing=True)]
    out.append(Step(ref.key, f"Create chore {name} (inactive, {len(tasks)} task(s))", "POST", "Chores", body,
                    needs=needs, on_exists=[
                        {"method": "POST", "path": f"{one}/tm1.Deactivate", "body": None, "ok_if_missing": True},
                        {"method": "DELETE", "path": one, "body": None, "ok_if_missing": True},
                        {"method": "POST", "path": "Chores", "body": body}]))
    return out


# ---------------------------------------------------------------------------- run
def _label(key: str) -> str:
    base, _, part = key.partition("#")
    return Ref.parse(base).label + (f" ({part})" if part else "")


def _exists(exc: Tm1Error) -> bool:
    text = (exc.tm1_message or "").lower()
    return exc.status in (400, 409) and any(w in text for w in ("exist", "duplicate", "already"))


def _cell_name(u: dict[str, Any]) -> str:
    import re as _re

    parts = [_re.findall(r"Elements\('(.*)'\)$", t)[0] if _re.findall(r"Elements\('(.*)'\)$", t) else t
             for t in u["Cells"][0]["Tuple@odata.bind"]]
    return " / ".join(p.replace("''", "'") for p in parts) + f" = {u.get('Value')!r}"


async def _split_send(client: Tm1Client, s: Step, cancelled: Callable[[], bool] | None) -> tuple[str, str]:
    """TM1 refused a batch of cell updates (one bad cell fails it all): halve it again and again, so every good
    cell is written and each refused one is named."""
    written = 0
    bad: list[str] = []

    async def go(rows: list[dict[str, Any]]) -> None:
        nonlocal written
        if cancelled is not None and cancelled():
            bad.append(f"{len(rows):,} not sent: cancelled")
            return
        try:
            await client.send("POST", s.path, rows)
            written += len(rows)
        except Tm1Error as exc:
            if len(rows) == 1:
                bad.append(f"{_cell_name(rows[0])}: {exc.tm1_message}")
                return
            mid = len(rows) // 2
            await go(rows[:mid])
            await go(rows[mid:])

    mid = len(s.body) // 2
    await go(s.body[:mid])
    await go(s.body[mid:])
    detail = f"TM1 refused the batch, so it was split: {written:,} of {len(s.body):,} written"
    if bad:
        detail += f"; {len(bad):,} refused: " + "; ".join(bad[:10]) + (" …" if len(bad) > 10 else "")
    return ("failed" if bad else "done"), detail


async def _one_by_one(client: Tm1Client, s: Step, first: Tm1Error,
                      cancelled: Callable[[], bool] | None = None) -> tuple[str, str]:
    """TM1 refused a batch: send each entry alone. Entries that exist already count as done."""
    added = there = 0
    errors: list[str] = []
    for row in s.body:
        if cancelled is not None and cancelled():
            errors.append(f"cancelled with {len(s.body) - added - there - len(errors):,} not sent")
            break
        try:
            await client.send("POST", s.path, row)
            added += 1
        except Tm1Error as exc:
            if _exists(exc):
                there += 1
            else:
                errors.append(f"{row.get('Name') or row.get('ComponentName') or row}: {exc.tm1_message}")
    detail = (f"The batch was refused ({first.tm1_message[:120]}), so each was sent alone: {added:,} added, "
              f"{there:,} already there" + (f", {len(errors):,} failed: " + "; ".join(errors[:5]) if errors else ""))
    return ("failed" if errors else "done"), detail


async def run_plan(plan: Plan, client: Tm1Client, conn: Any, *,
                   progress: Callable[[int, int, str], None] | None = None,
                   cancelled: Callable[[], bool] | None = None) -> Plan:
    """Send the plan's calls in order. Only to a connection marked Allow deploy. `cancelled` is asked before each
    call: once it says yes, the rest are marked cancelled (a call already sent finishes first)."""
    if not getattr(conn, "allow_deploy", False):
        raise PermissionError(f"Connection '{conn.id}' is not marked Allow deploy. Turn it on in the connection's "
                              "settings on the Connections page (test or scratch databases only).")
    failed: set[str] = set()
    calls = [s for s in plan.steps if s.method != "NOTE"]
    done = 0
    plan.started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    log.info("deploy start: package %s to %s (TM1 %s) by %s, %d call(s)", plan.package, plan.target, plan.version,
             plan.user or "?", len(calls))
    for s in plan.steps:
        if s.method == "NOTE":
            s.status = "skipped"
            continue
        if cancelled is not None and cancelled():
            s.status, s.detail = "cancelled", "not sent: the deploy was cancelled"
            continue
        done += 1
        if progress:
            progress(done, len(calls), s.what)
        blocked = [n for n in [s.group or s.item, *s.needs] if n in failed]
        if s.group and s.item in failed:
            blocked.append(s.item)
        if blocked:
            s.status, s.detail = "skipped", "needs " + ", ".join(_label(n) for n in dict.fromkeys(blocked)) + \
                ", which failed"
            log.info("step %d/%d skipped: %s | %s", done, len(calls), s.what[:160], s.detail)
            continue
        s.at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        t0 = time.monotonic()
        try:
            try:
                answer = await client.send(s.method, s.path, s.body)
                s.code = client.last_status
            except Tm1Error as exc:
                s.code = exc.status
                if s.split and isinstance(s.body, list) and len(s.body) > 1 and exc.status == 400:
                    s.status, s.detail = await _split_send(client, s, cancelled)
                    continue  # nothing waits on attribute values, so later batches still go
                if not (s.one_by_one and isinstance(s.body, list) and len(s.body) > 1 and exc.status in (400, 409)):
                    raise
                s.status, s.detail = await _one_by_one(client, s, exc, cancelled)
                if s.status == "failed":
                    failed.add(s.group or s.item)
                continue
            s.status = "done"
            if s.path.endswith("tm1.Compile"):
                errs = (answer or {}).get("value") or []
                if errs:
                    s.detail = f"{len(errs)} compile message(s): " + "; ".join(
                        str(e.get("Message") or e)[:120] for e in errs[:5])
        except Tm1Error as exc:
            if (s.ok_if_exists and _exists(exc)) or (s.ok_if_missing and exc.status == 404):
                s.status, s.detail = "done", "already so on the Target"
                continue
            if s.method == "POST" and _exists(exc) and (s.on_exists or s.exists_note):
                if s.exists_note:
                    s.status, s.detail = "done", s.exists_note
                    continue
                try:
                    for alt in s.on_exists:
                        try:
                            await client.send(alt["method"], alt["path"], alt.get("body"))
                        except Tm1Error as e2:
                            if not (alt.get("ok_if_missing") and e2.status == 404):
                                raise
                    s.status, s.detail = "done", "it already existed on the Target, so it was overwritten instead"
                except Exception as e3:
                    s.status, s.detail = "failed", "it already existed; overwriting it failed: " + describe_error(e3)
                    failed.add(s.group or s.item)
                continue
            if s.path.endswith("tm1.Compile"):
                s.status, s.detail = "done", "compile check not available: " + (exc.tm1_message or "")[:150]
                continue
            s.status, s.detail = "failed", describe_error(exc)
            failed.add(s.group or s.item)
        except Exception as exc:
            s.status, s.detail = "failed", describe_error(exc)
            failed.add(s.group or s.item)
        finally:
            s.ms = int((time.monotonic() - t0) * 1000)
            (log.warning if s.status == "failed" else log.info)(
                "step %d/%d %s in %d ms (HTTP %s): %s%s", done, len(calls), s.status, s.ms, s.code or "-",
                s.what[:160], f" | {s.detail[:400]}" if s.detail else "")
    plan.finished = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    plan.cancelled = any(s.status == "cancelled" for s in plan.steps)
    for ip in plan.items:
        if ip.status != "deploy":
            continue
        mine = [s for s in plan.steps if s.item == ip.item and s.method != "NOTE"]
        if any(s.status == "failed" for s in mine):
            ip.status = "failed"
            ip.reason = next((s.detail for s in mine if s.status == "failed"), "")
        elif any(s.status == "cancelled" for s in mine):
            sent = sum(1 for s in mine if s.status == "done")
            ip.status = "cancelled"
            ip.reason = (f"cancelled after {sent} of {len(mine)} call(s); compare again before the next deploy"
                         if sent else "cancelled before any call was sent")
        elif any(s.status == "skipped" for s in mine):
            ip.status = "failed"
            ip.reason = next(s.detail for s in mine if s.status == "skipped")
        else:
            ip.status = "done"
    counts: dict[str, int] = {}
    for s in calls:
        counts[s.status or "not sent"] = counts.get(s.status or "not sent", 0) + 1
    log.info("deploy end: package %s, %s", plan.package, ", ".join(f"{v} {k_}" for k_, v in counts.items()))
    return plan


# ---------------------------------------------------------------------------- run folder and log
def run_dir(root: Path, pkg_id: str) -> Path:
    return root / pkg_id / time.strftime("%Y%m%d-%H%M%S", time.gmtime())


def save_run(plan: Plan, folder: Path, *, dry_run: bool) -> Path:
    """plan.json (every call, its result), backup/ (the Target's copy of each item before it changed) and
    deploy-log-<time>.xlsx (one sheet of items with their findings, one of calls)."""
    folder.mkdir(parents=True, exist_ok=True)
    plan.run_id = plan.run_id or folder.name
    data = plan.as_dict() | {"dry_run": dry_run, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    atomic_write(folder / "plan.json", json.dumps(data, indent=1, ensure_ascii=False, default=str))
    if not dry_run:
        for key, obj in plan.backup.items():
            atomic_write(folder / "backup" / (rel_path(Ref.parse(key)) + ".json"),
                         json.dumps(obj, indent=1, ensure_ascii=False))
    write_log_xlsx(plan, folder / log_name(folder, dry_run), dry_run=dry_run)
    return folder


def log_name(folder: Path, dry_run: bool) -> str:
    """deploy-log-20261216T085018Z.xlsx: the run's date and time in UTC (the Z), from its folder name
    (20261216-085018); dry-run-log-... for a dry run."""
    stamp = folder.name.replace("-", "T", 1) + "Z" if re.fullmatch(r"\d{8}-\d{6}", folder.name) else folder.name
    return f"{'dry-run' if dry_run else 'deploy'}-log-{stamp}.xlsx"


def write_log_xlsx(plan: Plan, path: Path, *, dry_run: bool) -> Path:
    """The audit trail: a Run sheet (who, when, from where to where), Items (one row per item and finding) and
    Calls (one row per REST call with its UTC time, HTTP status and duration). Times are UTC (ending in Z)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    kind = "Dry run" if dry_run else ("Deploy (cancelled)" if plan.cancelled else "Deploy")
    wb = Workbook()
    ws0 = wb.active
    ws0.title = "Run"
    for k_, v in (("Run id", plan.run_id), ("Kind", kind), ("Package", plan.package), ("Source", plan.source),
                  ("Target", plan.target), ("Target TM1 version", plan.version), ("Run by", plan.user),
                  ("Logged (UTC)", plan.run_id and _iso(plan.run_id)), ("Started (UTC)", plan.started),
                  ("Finished (UTC)", plan.finished),
                  ("Items", len(plan.items)), ("Calls", sum(1 for s in plan.steps if s.method != "NOTE"))):
        ws0.append([k_, v])
    for c in ws0["A"]:
        c.font = Font(bold=True)
    for st_ in ("done", "failed", "skipped", "cancelled", "planned"):
        n = sum(1 for s in plan.steps if s.status == st_ and s.method != "NOTE")
        if n:
            ws0.append([f"Calls {st_}", n])
    ws0.append([])
    ws0.append(["Detail", "Calls sheet: one row per REST call (UTC time, user, object, endpoint, HTTP status, "
                          "result, duration, message). Items sheet: one row per object and finding."])
    ws0.cell(ws0.max_row, 2).font = Font(bold=True, color="1F4E79")

    ws = wb.create_sheet("Items")
    head = ["Run id", "Time (UTC)", "Run by", "Source", "Target", "Package", "Object type", "Object",
            "Deploy action", "Result", "Reason", "Level", "Finding"]
    ws.append(head)
    for ip in plan.items:
        r = Ref.parse(ip.item)
        levels = {f["text"]: f.get("level", "") for f in (ip.result or {}).get("findings", [])}
        at = max((s.at for s in plan.steps if s.item == ip.item and s.at), default="") or plan.started or \
            _iso(plan.run_id)  # its last call, or the run's start for an item with no call
        for f in ip.findings or [""]:
            ws.append([plan.run_id, at, plan.user, plan.source, plan.target, plan.package, r.type_label, r.label,
                       ip.action, ip.status, ip.reason, levels.get(f, "info" if f else ""), f])

    ws2 = wb.create_sheet("Calls")
    head2 = ["Run id", "#", "Time (UTC)", "Run by", "Target", "Object type", "Object", "What", "HTTP method",
             "Endpoint", "HTTP status", "Result", "Duration (ms)", "Message"]
    ws2.append(head2)
    for n, s in enumerate(plan.steps, 1):
        r = Ref.parse(s.item.partition("#")[0])
        ws2.append([plan.run_id, n, s.at, plan.user, plan.target, r.type_label, r.label, s.what, s.method, s.path,
                    s.code or "", s.status, s.ms if s.at else "", s.detail])
    for sheet, widths in ((ws0, [22, 60]), (ws, [18, 21, 26, 30, 30, 26, 12, 40, 14, 10, 50, 9, 90]),
                          (ws2, [18, 6, 21, 26, 30, 12, 40, 60, 8, 60, 8, 10, 10, 80])):
        for i, w in enumerate(widths):
            sheet.column_dimensions[chr(65 + i)].width = w
        if sheet is not ws0:
            for c in sheet[1]:
                c.font = Font(bold=True)
            sheet.freeze_panes = "A2"
            sheet.auto_filter.ref = sheet.dimensions
    wb.move_sheet(ws2, offset=-2)  # opens on Calls, the per-call audit trail; then Items, then Run
    wb.move_sheet(ws, offset=-1)
    wb.active = 0
    for sh in wb.worksheets:
        sh.sheet_view.tabSelected = sh is ws2
    wb.save(path)
    return path


def _iso(run_id: str) -> str:
    """20261216-085018 -> 2026-12-16T08:50:18Z"""
    try:
        d, t = run_id.split("-")[:2]
        return f"{d[:4]}-{d[4:6]}-{d[6:8]}T{t[:2]}:{t[2:4]}:{t[4:6]}Z"
    except ValueError:
        return ""


def list_runs(root: Path, pkg_id: str) -> list[dict[str, Any]]:
    out = []
    folder = root / pkg_id
    if not folder.exists():
        return out
    for d in sorted(folder.iterdir(), reverse=True):
        f = d / "plan.json"
        if not f.exists():
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        counts: dict[str, int] = {}
        for i in data.get("items", []):
            counts[i["status"]] = counts.get(i["status"], 0) + 1
        logs = sorted(d.glob("*.xlsx"))
        out.append({"folder": d, "log": logs[0] if logs else None,
                    "at": data.get("at", ""), "dry_run": data.get("dry_run", False),
                    "target": data.get("target", ""), "counts": counts, "steps": data.get("steps", []),
                    "items": data.get("items", [])})
    return out
