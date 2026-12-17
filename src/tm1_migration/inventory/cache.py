"""Disk cache of TM1 objects per connection and database, and the Inventory that reads through it.

Like PA-Code's local copy: every object read from a server is written to

    data/cache/<connection>/<database>/
        index.json                 per object: server timestamps, retrieved_at, sha256 of the body
        cube/Sales.json  rules/Sales.json  rules/Sales.rux  process/D-Load.json  process/D-Load.ti ...

An object is read again when its server timestamp (LastSchemaUpdate and the like, where the server has one) is newer
than the cached copy, when it has no timestamp and is older than max_age_h, or when the caller asks for fresh.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import json
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..tm1 import reader
from ..tm1.client import Tm1Client, Tm1Error
from ..tm1.objects import Ref, rel_path, safe_filename

log = logging.getLogger("tm1_migration.inventory")

CONCURRENCY = 4


def body_hash(body: Any) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp.", suffix=path.suffix)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _age_hours(iso: str | None) -> float:
    if not iso:
        return 1e9
    try:
        t = time.mktime(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
    except ValueError:
        return 1e9
    return (time.time() - t) / 3600


class DiskCache:
    def __init__(self, root: Path, conn_id: str, database: str) -> None:
        self.dir = root / safe_filename(conn_id) / safe_filename(database)
        self._index_path = self.dir / "index.json"
        self.index: dict[str, Any] = {"objects": {}, "lists": {}}
        if self._index_path.exists():
            try:
                self.index = json.loads(self._index_path.read_text(encoding="utf-8"))
                self.index.setdefault("objects", {})
                self.index.setdefault("lists", {})
            except (ValueError, OSError):
                pass

    def save_index(self) -> None:
        atomic_write(self._index_path, json.dumps(self.index, indent=1, ensure_ascii=False))

    def path_for(self, ref: Ref, suffix: str = ".json") -> Path:
        return self.dir / (rel_path(ref) + suffix)

    def entry(self, ref: Ref) -> dict[str, Any] | None:
        return self.index["objects"].get(ref.key)

    def get(self, ref: Ref) -> dict[str, Any] | None:
        e = self.entry(ref)
        if not e:
            return None
        if e.get("missing"):
            return {"ref": ref.key, "missing": True, "meta": {"retrieved_at": e.get("retrieved_at")}}
        p = self.path_for(ref)
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def put(self, obj: dict[str, Any], *, save: bool = True) -> None:
        ref = Ref.parse(obj["ref"])
        atomic_write(self.path_for(ref), json.dumps(obj, indent=1, ensure_ascii=False))
        if obj.get("text") is not None:
            ext = ".rux" if ref.type == "rules" else ".ti" if ref.type == "process" else ".txt"
            atomic_write(self.path_for(ref, ext), obj["text"])
        self.index["objects"][ref.key] = {"meta": obj.get("meta", {}), "sha": body_hash(obj.get("body")),
                                          "retrieved_at": obj.get("meta", {}).get("retrieved_at")}
        if save:
            self.save_index()

    def put_missing(self, ref: Ref) -> None:
        self.index["objects"][ref.key] = {"missing": True, "retrieved_at": reader.now_iso()}
        self.save_index()

    def set_list(self, name: str, value: Any) -> None:
        self.index["lists"][name] = {"value": value, "at": reader.now_iso()}
        self.save_index()

    def get_list(self, name: str, max_age_h: float | None = None) -> Any:
        e = self.index["lists"].get(name)
        if not e:
            return None
        if max_age_h is not None and _age_hours(e.get("at")) > max_age_h:
            return None
        return e.get("value")

    def clear(self) -> None:
        self.index = {"objects": {}, "lists": {}}
        self.save_index()


class Inventory:
    """Names and full objects of one database, read through the disk cache."""

    def __init__(self, client: Tm1Client | None, cache: DiskCache, *, max_age_h: float = 24,
                 offline: bool = False, max_members: int = reader.ELEMENT_CAP) -> None:
        self.c = client
        self.cache = cache
        self.max_age_h = max_age_h
        self.max_members = max_members  # hierarchies and static subsets larger than this are counted, not listed
        self.offline = offline or client is None
        self.ts_props: dict[str, list[str]] = cache.get_list("ts_props") or {}
        self.names: dict[str, list[dict[str, Any]]] = cache.get_list("names") or {}
        self.version: str = cache.get_list("version") or ""
        self._sem = asyncio.Semaphore(CONCURRENCY)
        self.on_read: Callable[[str], None] | None = None  # progress text while an object is read
        self._locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------ names
    async def connect(self) -> None:
        """Read the server version, which Last... properties it has, and the names of everything."""
        if self.offline:
            return
        assert self.c is not None
        try:
            self.version = await self.c.product_version()
            self.cache.set_list("version", self.version)
        except Exception:
            pass
        self.ts_props = await reader.timestamp_properties(self.c)
        self.cache.set_list("ts_props", self.ts_props)
        self.names = await reader.list_names(self.c, self.ts_props)
        try:
            meta = {n["name"].lower(): n.get("meta") or {} for n in self.names.get("cube", [])}
            self.names["rules"] = [{"name": n, "meta": meta.get(n.lower(), {})}
                                   for n in await reader.list_rules_cubes(self.c)]
        except Exception:  # the tree then has no Rules section; rules still come with their cube
            log.warning("could not list the cubes with rules", exc_info=True)
        self.cache.set_list("names", self.names)

    def name_list(self, typ: str, *, control: bool = False) -> list[str]:
        out = [n["name"] for n in self.names.get(typ, [])]
        if not control:
            out = [n for n in out if not n.startswith("}")]
        return sorted(out, key=str.lower)

    def server_meta(self, ref: Ref) -> dict[str, Any]:
        """Last... timestamps from the name listing (cubes, dimensions, processes, chores)."""
        base = ref.type if ref.type in ("cube", "dim", "process", "chore") else None
        if ref.type == "rules":
            base = "cube"
        if not base:
            return {}
        for n in self.names.get(base, []):
            if n["name"].lower() == ref.parts[0].lower():
                return n.get("meta") or {}
        return {}

    def exists(self, ref: Ref) -> bool | None:
        """True/False from the name listing where it covers the type; None when it does not."""
        base = {"cube": "cube", "dim": "dim", "process": "process", "chore": "chore", "rules": "rules"}.get(ref.type)
        if not base or base not in self.names:
            return None
        return any(n["name"].lower() == ref.parts[0].lower() for n in self.names[base])

    # ------------------------------------------------------------------ objects
    def _stale(self, ref: Ref, cached: dict[str, Any]) -> bool:
        server = self.server_meta(ref)
        mine = cached.get("meta") or {}
        if ref.type in ("dim", "subset") and not cached.get("missing"):
            if mine.get("partial"):
                return True  # a subset listed by name only; read it in full
            mdx = ref.type == "subset" and (cached.get("body") or {}).get("Expression")
            if not mdx and mine.get("member_limit", reader.ELEMENT_CAP) != self.max_members:
                return True  # read with a different member limit
        stamped = [key for key in server if key.startswith("Last")]
        if stamped:
            return any(server.get(key) != mine.get(key) for key in stamped if key != "LastDataUpdate")
        return _age_hours(mine.get("retrieved_at")) > self.max_age_h

    async def get(self, ref: Ref, *, fresh: bool = False) -> dict[str, Any] | None:
        """The object, or None if it does not exist on this server."""
        cached = self.cache.get(ref)
        if cached is not None and (self.offline or (not fresh and not self._stale(ref, cached))):
            return None if cached.get("missing") else cached
        if self.offline:
            return None
        lock = self._locks.setdefault(self._fetch_key(ref), asyncio.Lock())
        async with lock:
            cached = self.cache.get(ref)  # another task may have just fetched it
            if cached is not None and not fresh and not self._stale(ref, cached):
                return None if cached.get("missing") else cached
            async with self._sem:
                await self._fetch(ref)
        got = self.cache.get(ref)
        return None if got is None or got.get("missing") else got

    def cached(self, ref: Ref) -> dict[str, Any] | None:
        got = self.cache.get(ref)
        return None if got is None or got.get("missing") else got

    @staticmethod
    def _fetch_key(ref: Ref) -> str:
        if ref.type in ("cube", "rules"):
            return f"cube:{ref.parts[0].lower()}"
        if ref.type == "dim":
            return f"dim:{ref.parts[0].lower()}"
        if ref.type == "view":
            return f"views:{ref.parts[0].lower()}"
        return ref.key.lower()

    async def _fetch(self, ref: Ref) -> None:
        assert self.c is not None
        try:
            if ref.type in ("cube", "rules"):
                self._say(f"Reading cube {ref.parts[0]}")
                cube, rules = await reader.read_cube(self.c, ref.parts[0])
                self.cache.put(cube, save=False)
                rref = Ref.rules(ref.parts[0])
                if rules:
                    self.cache.put(rules)
                else:
                    self.cache.put_missing(rref)
            elif ref.type == "dim":
                self._say(f"Reading dimension {ref.parts[0]} (elements up to {self.max_members:,} per hierarchy)")
                dim, _ = await reader.read_dimension(self.c, ref.parts[0], max_members=self.max_members)
                self.cache.put(dim)
            elif ref.type == "subset":
                dim, hier, name = ref.parts
                self._say(f"Reading subset {dim}:{name}")
                self.cache.put(await reader.read_subset(self.c, dim, hier, name, max_members=self.max_members))
            elif ref.type == "view":
                self._say(f"Reading views of {ref.parts[0]}")
                views = await reader.read_views(self.c, ref.parts[0])
                for v in views:
                    self.cache.put(v, save=False)
                self.cache.set_list(f"views:{ref.parts[0].lower()}", [v["ref"] for v in views])
                if ref.key not in {v["ref"] for v in views}:
                    self.cache.put_missing(ref)
            elif ref.type == "process":
                self._say(f"Reading process {ref.parts[0]}")
                self.cache.put(await reader.read_process(self.c, ref.parts[0]))
            elif ref.type == "chore":
                self.cache.put(await reader.read_chore(self.c, ref.parts[0]))
        except Tm1Error as exc:
            if exc.status == 404:
                self.cache.put_missing(ref)
                if ref.type == "cube":
                    self.cache.put_missing(Ref.rules(ref.parts[0]))
                return
            raise

    async def views_of(self, cube: str, *, fresh: bool = False) -> list[Ref]:
        lst = None if fresh else self.cache.get_list(f"views:{cube.lower()}", None if self.offline else self.max_age_h)
        if lst is None and not self.offline:
            async with self._sem:
                try:
                    views = await reader.read_views(self.c, cube)  # type: ignore[arg-type]
                except Tm1Error as exc:
                    if exc.status != 404:
                        raise
                    views = []
            for v in views:
                self.cache.put(v, save=False)
            lst = [v["ref"] for v in views]
            self.cache.set_list(f"views:{cube.lower()}", lst)
        return [Ref.parse(x) for x in lst or []]

    async def drill_names(self, drill_cube: str, dims: list[str]) -> list[str]:
        """Drill names held as values in a }CubeDrill_ cube (read once, cached with the cache age)."""
        key = f"drillnames:{drill_cube.lower()}"
        got = self.cache.get_list(key, None if self.offline else self.max_age_h)
        if got is None and not self.offline:
            self._say(f"Reading drill assignments in {drill_cube}")
            async with self._sem:
                got = await reader.string_cells(self.c, drill_cube, dims)  # type: ignore[arg-type]
            self.cache.set_list(key, got)
        return list(got or [])

    def _say(self, msg: str) -> None:
        log.debug("%s/%s: %s", self.cache.dir.parent.name, self.cache.dir.name, msg)
        if self.on_read:
            self.on_read(msg)

    def _put_subsets(self, dim: str, subsets: list[dict[str, Any]]) -> list[str]:
        names = []
        for s in subsets:
            have = self.cache.get(Ref.parse(s["ref"]))
            keep = (have and not have.get("missing") and not (have.get("meta") or {}).get("partial")
                    and (have.get("body") or {}).get("Expression") == s["body"].get("Expression")
                    and not s["body"].get("Expression"))
            if not keep:  # do not replace a fully read static subset with its name-only listing
                self.cache.put(s, save=False)
            names.append(s["ref"])
        self.cache.set_list(f"subsets:{dim.lower()}", names)
        return names

    async def subsets_of(self, dim: str, *, fresh: bool = False) -> list[Ref]:
        """The dimension's public subsets. Reads only the subsets, never the whole dimension."""
        key = f"subsets:{dim.lower()}"
        lst = None if fresh else self.cache.get_list(key, None if self.offline else self.max_age_h)
        if lst is None and not self.offline:
            lock = self._locks.setdefault(f"subsets:{dim.lower()}", asyncio.Lock())
            async with lock:
                lst = None if fresh else self.cache.get_list(key, self.max_age_h)
                if lst is None:
                    self._say(f"Reading subsets of {dim}")
                    async with self._sem:
                        try:
                            subsets = await reader.read_subsets(self.c, dim)  # type: ignore[arg-type]
                        except Tm1Error as exc:
                            if exc.status != 404:
                                raise
                            subsets = []
                    lst = self._put_subsets(dim, subsets)
        return [Ref.parse(x) for x in lst or []]

    async def all_processes(self, *, fresh: bool = False,
                            progress: Callable[[str], None] | None = None) -> list[dict[str, Any]]:
        """Every process with its code, for the reverse lookup. Read in one call, then cached."""
        names = self.cache.get_list("all_processes", None if self.offline else self.max_age_h)
        if names is not None and not fresh:
            out = [self.cache.get(Ref.parse(n)) for n in names]
            return [o for o in out if o and not o.get("missing")]
        if self.offline:
            return []
        if progress:
            progress("Reading every process for the dependency index")
        async with self._sem:
            procs = await reader.read_all_processes(self.c)  # type: ignore[arg-type]
        for p in procs:
            self.cache.put(p, save=False)
        self.cache.set_list("all_processes", [p["ref"] for p in procs])
        return procs

    def clear(self) -> None:
        self.cache.clear()
