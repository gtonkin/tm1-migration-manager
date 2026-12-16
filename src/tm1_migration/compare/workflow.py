"""The Compare tab's work without the UI: list the picked objects and their dependencies, then compare each with
Target. Kept separate from the page so it can be tested with a mocked server."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..core.errors import describe_error
from ..deps import graph
from ..inventory.cache import Inventory
from ..tm1 import reader
from ..tm1.objects import Ref, sort_key
from . import engine

log = logging.getLogger("tm1_migration.compare")


@dataclass
class Row:
    ref: Ref
    via: list[dict[str, str]] = field(default_factory=list)
    confidence: str = "exact"
    root: bool = False
    source_meta: dict[str, Any] = field(default_factory=dict)
    target_meta: dict[str, Any] = field(default_factory=dict)
    result: engine.Result | None = None
    unresolved: graph.Unresolved | None = None
    error: str = ""

    @property
    def key(self) -> str:
        return self.ref.key if not self.unresolved else f"unresolved:{id(self.unresolved)}"

    @property
    def status(self) -> str:
        if self.unresolved:
            return "Unresolved"
        if self.error:
            return "Error"
        return self.result.status if self.result else "Not compared"

    @property
    def link(self) -> str:
        """How this row was found, in words: 'selected', 'writes (CellPutN in Data line 4)'."""
        if self.unresolved:
            return f"{self.unresolved.function}: {self.unresolved.expr}"
        parts = []
        for v in self.via[:3]:
            if v["kind"] == "selected":
                parts.append("selected")
                continue
            src = Ref.parse(v["from"]).label if v.get("from") else ""
            txt = f"{v['kind']} {src}".strip()
            if v.get("detail"):
                txt += f" ({v['detail']})"
            parts.append(txt)
        more = len(self.via) - 3
        return "; ".join(parts) + (f"; +{more} more" if more > 0 else "")


def last_updated(meta: dict[str, Any]) -> str:
    """The most useful timestamp to show: the server's schema or other Last... time, else when it was read."""
    for k in ("LastSchemaUpdate", "LastUpdated", "LastUpdate"):
        if meta.get(k):
            return str(meta[k])[:19].replace("T", " ")
    lasts = [v for k, v in meta.items() if k.startswith("Last") and k != "LastDataUpdate" and v]
    if lasts:
        return str(lasts[0])[:19].replace("T", " ")
    if meta.get("retrieved_at"):
        return "read " + str(meta["retrieved_at"])[:16].replace("T", " ")
    return ""


async def resolve_lookups(inv: Inventory, needed: set[tuple[str, tuple[str, ...]]]) -> dict:
    """Read the config cells that TI names come from (CellGetS with literal coordinates). Read-only."""
    out: dict[tuple[str, tuple[str, ...]], str] = {}
    for cube, coords in sorted(needed):
        try:
            c = await inv.get(Ref.cube(cube))
            if not c or inv.c is None:
                continue
            val = await reader.cell_value(inv.c, cube, c["body"]["Dimensions"], list(coords))
            if isinstance(val, str) and val:
                out[(cube, coords)] = val
        except Exception:
            continue
    return out


async def discover_rows(inv: Inventory, roots: list[Ref], opts: graph.Options, index: graph.ProcessIndex,
                        *, resolve_cells: bool = False, excluded: Callable[[str], bool] = lambda _n: False,
                        progress: Callable[[str], None] | None = None) -> tuple[list[Row], graph.DepResult]:
    res = await graph.discover(inv, roots, opts, index, progress)
    if resolve_cells and res.lookups_needed:
        if progress:
            progress(f"Reading {len(res.lookups_needed)} config cell(s) on Source")
        found = await resolve_lookups(inv, res.lookups_needed)
        if found:
            opts.lookups.update(found)
            res = await graph.discover(inv, roots, opts, index, progress)
    rows: list[Row] = []
    for it in res.items.values():
        if not it.is_root and excluded(it.ref.name):
            continue
        if not opts.control and not it.is_root and it.ref.is_control and \
                not any(v.kind == "control" for v in it.via):
            continue
        obj = inv.cached(it.ref)
        rows.append(Row(it.ref, [v.as_dict() for v in it.via], it.confidence, it.is_root,
                        source_meta=(obj or {}).get("meta", {}) or inv.server_meta(it.ref)))
    rows.sort(key=lambda r: (not r.root, sort_key(r.ref)))
    for u in res.unresolved:
        rows.append(Row(Ref.parse(u.source), unresolved=u, confidence="unresolved"))
    return rows, res


async def compare_rows(rows: list[Row], src: Inventory, tgt: Inventory, *,
                       progress: Callable[[int, int, str], None] | None = None) -> None:
    """Fill each row's result. Target is always read fresh; Source comes from the cache when current."""
    todo = [r for r in rows if not r.unresolved]
    done = 0
    sem = asyncio.Semaphore(4)
    refreshed: set[str] = set()  # Target reads made in this run: a cube read also brings its rules, a dimension its
    # subsets, and a view read all views of that cube

    def group(ref: Ref) -> str:
        if ref.type == "subset":  # subsets are read one by one, not with their dimension
            return ref.key.lower()
        return {"rules": "cube"}.get(ref.type, ref.type) + ":" + ref.parts[0].lower()

    async def one(r: Row) -> None:
        nonlocal done
        async with sem:
            try:
                s = await src.get(r.ref)
                g = group(r.ref)
                t = await tgt.get(r.ref, fresh=g not in refreshed)
                refreshed.add(g)
                r.source_meta = (s or {}).get("meta", {})
                r.target_meta = (t or {}).get("meta", {}) if t else {}
                r.result = engine.compare(r.ref, s, t, target_version=tgt.version)
                r.error = ""
            except Exception as exc:  # one failed read does not stop the rest
                log.warning("compare of %s failed", r.ref.key, exc_info=True)
                r.error = describe_error(exc)
                r.result = engine.Result("Error", findings=[engine.Finding("blocker", r.error.replace("\n", " · ")[:500])])
        done += 1
        if progress:
            progress(done, len(todo), r.ref.label)

    # objects that bring others with them first (dimensions, cubes, one view per cube), then the rest
    firsts, rest, seen = [], [], set()
    for r in todo:
        g = group(r.ref)
        (rest if g in seen else firsts).append(r)
        seen.add(g)
    await asyncio.gather(*(one(r) for r in firsts))
    await asyncio.gather(*(one(r) for r in rest))


def default_ticked(row: Row) -> bool:
    return row.status in ("New", "Differs") or (row.status == "Not compared" and not row.unresolved)
