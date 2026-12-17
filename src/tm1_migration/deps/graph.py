"""Dependency discovery: given the objects you picked, list everything that goes with them, and why.

Only the picked objects are expanded. What they pull in is listed but not expanded again, so picking the Sales cube
lists the cubes its rules read without listing those cubes' own rules and processes.

    cube        dimensions (always); with dependencies: rules, public views, each dimension's public subsets,
                processes that read or write it, cubes and dimensions its rules reference;
                with control objects: }ElementAttributes_, }ElementSecurity_, }CellSecurity_, }PickList_ ...
    dimension   with dependencies: public subsets; with control objects: its attribute and security cubes and
                the }ElementAttributes_ dimension
    process     with dependencies: cubes and dimensions it reads or writes, processes it calls, chores that run it
    chore       its processes
    view        its cube, named subsets on its axes, dimensions named in its MDX
    subset      its dimension, names in its MDX
    rules       its cube, the cubes and dimensions it references
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..core.errors import describe_error
from ..inventory.cache import Inventory, body_hash
from ..tm1.objects import Ref
from . import ti
from .refs import mdx_names, rule_refs

log = logging.getLogger("tm1_migration.deps")

CONFIDENCE_RANK = {"exact": 0, "structure": 0, "default": 1, "lookup": 2, "pattern": 3, "unresolved": 4}


def norm(name: str) -> str:
    """TM1 names ignore case and spaces."""
    return name.replace(" ", "").lower()


@dataclass
class Via:
    source: str        # key of the object that pulled this one in ("" for one you picked)
    kind: str          # selected, dimension, rules, view, subset, rule reference, feeder target, writes, reads,
                       # calls, runs, control, data source, mdx
    confidence: str = "exact"
    detail: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"from": self.source, "kind": self.kind, "confidence": self.confidence, "detail": self.detail}


@dataclass
class Item:
    ref: Ref
    via: list[Via] = field(default_factory=list)

    @property
    def confidence(self) -> str:
        return min((v.confidence for v in self.via), key=lambda c: CONFIDENCE_RANK.get(c, 9), default="exact")

    @property
    def is_root(self) -> bool:
        return any(v.kind == "selected" for v in self.via)


@dataclass
class Unresolved:
    source: str
    what: str          # "cube", "dim", "process" or "cube or dimension"
    function: str
    expr: str
    where: str
    note: str = ""


@dataclass
class DepResult:
    items: dict[str, Item] = field(default_factory=dict)
    unresolved: list[Unresolved] = field(default_factory=list)
    lookups_needed: set[tuple[str, tuple[str, ...]]] = field(default_factory=set)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)  # reads that failed; the rest of the result still stands

    def add(self, ref: Ref, via: Via) -> Item:
        it = self.items.get(ref.key)
        if it is None:
            it = self.items[ref.key] = Item(ref)
        if not any(v.source == via.source and v.kind == via.kind for v in it.via):
            it.via.append(via)
        return it


@dataclass
class Options:
    control: bool = False
    dependencies: bool = True
    all_subsets: bool = False  # a cube brings every public subset of its dimensions (off: only those its views use)
    lookups: dict[tuple[str, tuple[str, ...]], str] = field(default_factory=dict)


# Control objects that belong to one cube or dimension: the prefix + its name.
CONTROL_FOR_CUBE = ("}CellSecurity_", "}PickList_", "}CubeDrill_", "}SecurityOverlayGlobal_")
CONTROL_FOR_DIM = ("}ElementAttributes_", "}ElementSecurity_")  # each is a cube; }ElementAttributes_ is a dim too
DRILL_PROCESS = "}Drill_"  # + the drill name held in }CubeDrill_<cube> (cells or rules)
_RULE_STRING = re.compile(r"S\s*:\s*'((?:[^']|'')+)'", re.I)


class ProcessIndex:
    """Every process analysed once, so 'which processes write to Sales?' is a lookup."""

    def __init__(self) -> None:
        self.by_name: dict[str, ti.TiAnalysis] = {}
        self._hash: dict[str, str] = {}

    def update(self, procs: list[dict[str, Any]], lookups: dict | None = None) -> None:
        for p in procs:
            h = body_hash(p["body"]) + str(sorted((lookups or {}).items()))
            name = p["body"]["Name"]
            if self._hash.get(name) == h:
                continue
            self.by_name[name] = ti.analyse(p["body"], lookups)
            self._hash[name] = h

    def users_of(self, typ: str, name: str, resolver: Callable[[str, str], list[tuple[str, str]]]
                 ) -> list[tuple[str, ti.TiRef, str]]:
        """(process, ref, confidence) for processes whose code names this cube or dimension."""
        target = norm(name)
        out = []
        for pname, a in self.by_name.items():
            for r in a.refs:
                if r.obj_type != typ or r.template == ti.WILD:
                    continue
                for resolved, conf in resolver(typ, r.template):
                    if norm(resolved) == target:
                        out.append((pname, r, conf if r.confidence == "exact" else r.confidence))
        return out


class Resolver:
    """Turns a TI name or pattern into real object names from the inventory."""

    def __init__(self, inv: Inventory) -> None:
        self.inv = inv
        self._names: dict[str, dict[str, str]] = {}

    def names(self, typ: str) -> dict[str, str]:
        if typ not in self._names:
            self._names[typ] = {norm(n): n for n in self.inv.name_list(typ, control=True)}
        return self._names[typ]

    def __call__(self, typ: str, template: str) -> list[tuple[str, str]]:
        names = self.names(typ)
        if ti.WILD not in template:
            hit = names.get(norm(template))
            return [(hit, "exact")] if hit else []
        rx = re.compile("^" + ".*".join(re.escape(norm(p)) for p in template.split(ti.WILD)) + "$")
        return [(n, "pattern") for k, n in names.items() if rx.match(k)]


async def discover(inv: Inventory, roots: list[Ref], opts: Options, index: ProcessIndex | None = None,
                   progress: Callable[[str], None] | None = None) -> DepResult:
    res = DepResult()
    resolve = Resolver(inv)
    say = progress or (lambda _m: None)
    need_index = opts.dependencies and any(r.type in ("cube", "dim", "process") for r in roots)
    if need_index:
        if index is None:
            index = ProcessIndex()
        say("Indexing processes")
        index.update(await inv.all_processes(progress=say), opts.lookups)
    for root in roots:
        res.add(root, Via("", "selected"))
        say(f"Reading {root.label}")
        try:
            await _root(inv, root, opts, res, resolve, index)
        except Exception as exc:  # keep what was found so far; say what failed
            log.warning("discovery of %s failed", root.key, exc_info=True)
            res.errors.append(f"{root.label}: {describe_error(exc)}")
    if index is not None:
        for a in index.by_name.values():
            res.lookups_needed |= a.lookups_needed
    return res


async def _root(inv, root: Ref, opts: Options, res: DepResult, resolve: Resolver, index) -> None:
    if not opts.dependencies:
        # Include dependencies off: only what was picked (and, with Control objects on, its control objects)
        if opts.control and root.type in ("cube", "dim"):
            if root.type == "cube":
                await _cube_control(inv, root.name, res, resolve)
            else:
                await _dim_control(inv, root.name, res, resolve)
        return
    if root.type == "cube":
        await _cube(inv, root, opts, res, resolve, index)
    elif root.type == "rules":
        res.add(Ref.cube(root.parts[0]), Via(root.key, "cube"))
        await _rules_refs(inv, root, res, resolve)
    elif root.type == "dim":
        await _dim(inv, root, opts, res, resolve)
    elif root.type == "process":
        await _process(inv, root, opts, res, resolve, index)
    elif root.type == "chore":
        await _chore(inv, root, res, resolve)
    elif root.type == "view":
        await _view(inv, root, res, resolve)
    elif root.type == "subset":
        await _subset(inv, root, res, resolve)


async def _cube(inv, root: Ref, opts: Options, res: DepResult, resolve: Resolver, index) -> None:
    cube = await inv.get(root)
    if cube is None:
        res.warnings.append(f"Cube {root.name} was not found on the source")
        return
    dims = cube["body"]["Dimensions"]
    for d in dims:
        if d.lower() == "sandboxes":
            continue
        res.add(Ref.dim(d), Via(root.key, "dimension", "structure"))
    if opts.dependencies:
        rules = await inv.get(Ref.rules(root.name))
        if rules:
            rref = Ref.rules(root.name)
            res.add(rref, Via(root.key, "rules", "structure"))
            await _rules_refs(inv, rref, res, resolve)
        for v in await inv.views_of(root.name):
            if v.name.startswith("}") and not opts.control:
                continue
            res.add(v, Via(root.key, "view", "structure"))
            await _view_subsets(inv, v, res)  # the subsets this view uses, not every subset of every dimension
        for d in dims:
            if d.lower() == "sandboxes" or not opts.all_subsets:
                continue
            try:
                subsets = await inv.subsets_of(d)
            except Exception as exc:
                log.warning("subsets of %s failed", d, exc_info=True)
                res.errors.append(f"Subsets of {d}: {describe_error(exc)}")
                continue
            for s in subsets:
                if s.name.startswith("}") and not opts.control:
                    continue
                res.add(s, Via(Ref.dim(d).key, "subset", "structure"))
        if index is not None:
            for pname, r, conf in index.users_of("cube", root.name, resolve):
                res.add(Ref.process(pname), Via(root.key, r.action, conf,
                                                f"{r.function} in {r.tab}" + (f" line {r.line}" if r.line else "")))
    if opts.control:
        await _cube_control(inv, root.name, res, resolve)
        for d in dims:
            if d.lower() != "sandboxes":
                await _dim_control(inv, d, res, resolve)


def _control_cube(inv, name: str, owner: Ref, res: DepResult, resolve: Resolver, kind: str = "control") -> list[str]:
    """Add a control cube (and its rules, when it has any) found for owner. Returns the real names found."""
    found = []
    for hit, _ in resolve("cube", name):
        res.add(Ref.cube(hit), Via(owner.key, kind))
        if inv.exists(Ref.rules(hit)):
            res.add(Ref.rules(hit), Via(Ref.cube(hit).key, "rules", "structure"))
        found.append(hit)
    return found


async def _cube_control(inv, cube: str, res: DepResult, resolve: Resolver) -> None:
    owner = Ref.cube(cube)
    for pat in CONTROL_FOR_CUBE:
        for hit in _control_cube(inv, pat + cube, owner, res, resolve):
            if pat == "}SecurityOverlayGlobal_":
                for d, _ in resolve("dim", "}SecurityOverlay"):
                    res.add(Ref.dim(d), Via(Ref.cube(hit).key, "dimension", "structure"))
            if pat == "}CubeDrill_":
                await _drill_processes(inv, hit, res, resolve)


async def _drill_processes(inv, drill_cube: str, res: DepResult, resolve: Resolver) -> None:
    """The }Drill_ processes a }CubeDrill_ cube points at: drill names from its rules and its cells."""
    owner = Ref.cube(drill_cube)
    names: list[tuple[str, str]] = []
    rules = await inv.get(Ref.rules(drill_cube)) if inv.exists(Ref.rules(drill_cube)) else None
    for m in _RULE_STRING.finditer((rules or {}).get("text") or ""):
        names.append((m.group(1).replace("''", "'"), "rules"))
    cube = await inv.get(owner)
    if cube and not inv.offline:
        try:
            for v in await inv.drill_names(drill_cube, cube["body"]["Dimensions"]):
                names.append((v, "cell"))
        except Exception as exc:  # the rules and the name pattern below still apply
            log.warning("drill names in %s could not be read", drill_cube, exc_info=True)
            res.warnings.append(f"Drill assignments in {drill_cube} could not be read: {describe_error(exc)}")
    seen = set()
    for n, where in names:
        for hit, _ in resolve("process", n if n.startswith(DRILL_PROCESS) else DRILL_PROCESS + n):
            if hit not in seen:
                seen.add(hit)
                res.add(Ref.process(hit), Via(owner.key, "drill", "exact", f"drill assignment ({where})"))
    target = drill_cube[len("}CubeDrill_"):]
    for hit, conf in resolve("process", f"{DRILL_PROCESS}{target}*"):
        if hit not in seen:
            res.add(Ref.process(hit), Via(owner.key, "drill", conf, "name matches the cube"))


async def _dim_control(inv, d: str, res: DepResult, resolve: Resolver) -> None:
    owner = Ref.dim(d)
    for pat in CONTROL_FOR_DIM:
        name = pat + d
        _control_cube(inv, name, owner, res, resolve)
        for hit, _ in resolve("dim", name):
            res.add(Ref.dim(hit), Via(owner.key, "control"))
    # picklists on the attribute cube: }PickList_}ElementAttributes_<dim>
    _control_cube(inv, "}PickList_}ElementAttributes_" + d, owner, res, resolve)


async def _rules_refs(inv, rref: Ref, res: DepResult, resolve: Resolver) -> None:
    rules = await inv.get(rref)
    if not rules:
        return
    for r in rule_refs(rules["body"]["Rules"]):
        typ = "dim" if r.kind == "dim" else "cube"
        kind = {"db": "rule reference", "feeder": "feeder target", "dim": "rule reference"}[r.kind]
        if r.name is None:
            res.unresolved.append(Unresolved(rref.key, typ, r.function, r.text, f"line {r.line}",
                                             "name is not a literal"))
            continue
        if r.name.lower() == rref.parts[0].lower() and typ == "cube":
            continue
        hits = resolve(typ, r.name)
        if not hits:
            res.unresolved.append(Unresolved(rref.key, typ, r.function, r.name, f"line {r.line}",
                                             "not found on the source"))
        for hit, _ in hits:
            ref = Ref.cube(hit) if typ == "cube" else Ref.dim(hit)
            res.add(ref, Via(rref.key, kind, "exact", f"{r.function} line {r.line}"))


async def _dim(inv, root: Ref, opts: Options, res: DepResult, resolve: Resolver) -> None:
    if opts.dependencies:
        for s in await inv.subsets_of(root.name):
            if s.name.startswith("}") and not opts.control:
                continue
            res.add(s, Via(root.key, "subset", "structure"))
    if opts.control:
        await _dim_control(inv, root.name, res, resolve)


async def _process(inv, root: Ref, opts: Options, res: DepResult, resolve: Resolver, index) -> None:
    p = await inv.get(root)
    if p is None:
        res.warnings.append(f"Process {root.name} was not found on the source")
        return
    if not opts.dependencies:
        return
    a = ti.analyse(p["body"], opts.lookups)
    res.lookups_needed |= a.lookups_needed
    for r in a.refs:
        where = f"{r.function} in {r.tab}" + (f" line {r.line}" if r.line else "")
        if r.obj_type == "mdxname":
            for typ in ("dim", "cube"):
                for hit, _ in resolve(typ, r.template):
                    res.add(Ref.dim(hit) if typ == "dim" else Ref.cube(hit), Via(root.key, "mdx", r.confidence, where))
            continue
        if r.template == ti.WILD:
            res.unresolved.append(Unresolved(root.key, r.obj_type, r.function, r.expr, f"{r.tab} line {r.line}"))
            continue
        hits = resolve(r.obj_type, r.template)
        if not hits:
            note = "no object matches the pattern" if r.is_pattern else "not found on the source"
            res.unresolved.append(Unresolved(root.key, r.obj_type, r.function, r.template, f"{r.tab} line {r.line}",
                                             note))
        for hit, hconf in hits:
            ref = {"cube": Ref.cube, "dim": Ref.dim, "process": Ref.process}[r.obj_type](hit)
            conf = r.confidence if r.confidence != "exact" else hconf
            res.add(ref, Via(root.key, r.action, conf, where))
    for cname in inv.name_list("chore", control=True):
        ch = await inv.get(Ref.chore(cname))
        if ch and any((t.get("Process") or "").lower() == root.name.lower() for t in ch["body"].get("Tasks", [])):
            res.add(Ref.chore(cname), Via(root.key, "runs", "exact", "chore task"))


async def _chore(inv, root: Ref, res: DepResult, resolve: Resolver) -> None:
    ch = await inv.get(root)
    if not ch:
        return
    for t in ch["body"].get("Tasks", []):
        name = t.get("Process")
        if not name:
            continue
        hits = resolve("process", name)
        if not hits:
            res.unresolved.append(Unresolved(root.key, "process", "chore task", name, "", "not found on the source"))
        for hit, _ in hits:
            res.add(Ref.process(hit), Via(root.key, "calls", "exact", "chore task"))


async def _view(inv, root: Ref, res: DepResult, resolve: Resolver) -> None:
    res.add(Ref.cube(root.parts[0]), Via(root.key, "cube", "structure"))
    v = await inv.get(root)
    if not v:
        return
    b = v["body"]
    for axis in ("Columns", "Rows", "Titles"):
        for a in b.get(axis, []):
            if a.get("Subset"):
                res.add(Ref.subset(a["Dimension"], a["Hierarchy"], a["Subset"]), Via(root.key, "subset", "structure"))
            elif a.get("Dimension"):
                res.add(Ref.dim(a["Dimension"]), Via(root.key, "dimension", "structure"))
    for name in mdx_names(b.get("MDX")):
        for hit, _ in resolve("dim", name):
            res.add(Ref.dim(hit), Via(root.key, "mdx", "exact"))


async def _view_subsets(inv, v: Ref, res: DepResult) -> None:
    obj = inv.cached(v) or await inv.get(v)
    for axis in ("Columns", "Rows", "Titles"):
        for a in (obj or {}).get("body", {}).get(axis, []):
            if a.get("Subset"):
                res.add(Ref.subset(a["Dimension"], a["Hierarchy"], a["Subset"]), Via(v.key, "subset", "structure"))


async def _subset(inv, root: Ref, res: DepResult, resolve: Resolver) -> None:
    res.add(Ref.dim(root.parts[0]), Via(root.key, "dimension", "structure"))
    s = await inv.get(root)
    if not s:
        return
    for name in mdx_names(s["body"].get("Expression")):
        if norm(name) == norm(root.parts[0]):
            continue
        for typ in ("dim", "cube"):
            for hit, _ in resolve(typ, name):
                res.add(Ref.dim(hit) if typ == "dim" else Ref.cube(hit), Via(root.key, "mdx", "exact"))


def used_by(inv: Inventory, ref: Ref) -> list[Ref]:
    """Cached cubes that use a dimension (for the 'Used by' note). Uses only what is already in the cache."""
    if ref.type != "dim":
        return []
    out = []
    for cname in inv.name_list("cube", control=True):
        c = inv.cached(Ref.cube(cname))
        if c and any(norm(d) == norm(ref.name) for d in c["body"]["Dimensions"]):
            out.append(Ref.cube(cname))
    return out
