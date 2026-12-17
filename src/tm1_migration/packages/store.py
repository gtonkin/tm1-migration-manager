"""Deployment packages: one folder each under data/packages/, saved on every add and remove.

    data/packages/<id>/
        package.json                  the manifest (Package below)
        objects/<type>/<name>.json    a frozen copy of each object as it was when added
        objects/rules/Sales.rux, objects/process/<name>.ti   readable copies

The frozen copy is what Phase 2 deploys, so what you reviewed is what goes out. source_hash lets the app warn when
the object has changed on Source since it was added.
"""

from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ..inventory.cache import atomic_write, body_hash
from ..tm1.objects import Ref, rel_path, sort_key

SCHEMA = 1


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Endpoint(BaseModel):
    conn: str = ""
    database: str = ""
    version: str = ""


class PackageItem(BaseModel):
    ref: str
    added: str = Field(default_factory=now_iso)
    reason: str = "dependency"                 # selected or dependency
    via: list[dict[str, str]] = Field(default_factory=list)
    source_hash: str = ""
    source_meta: dict[str, Any] = Field(default_factory=dict)
    target_meta: dict[str, Any] = Field(default_factory=dict)
    status: str = "Not compared"
    action: str = ""                           # deploy action from the last compare (see compare.engine)
    plus: int = 0
    minus: int = 0
    findings: list[dict[str, str]] = Field(default_factory=list)
    compared_at: str = ""
    note: str = ""

    @property
    def r(self) -> Ref:
        return Ref.parse(self.ref)


class Package(BaseModel):
    schema_: int = Field(default=SCHEMA, alias="schema")
    id: str
    name: str
    description: str = ""
    created: str = Field(default_factory=now_iso)
    updated: str = Field(default_factory=now_iso)
    source: Endpoint = Field(default_factory=Endpoint)
    target: Endpoint = Field(default_factory=Endpoint)
    options: dict[str, Any] = Field(default_factory=lambda: {"control": False, "dependencies": True})
    roots: list[str] = Field(default_factory=list)
    items: list[PackageItem] = Field(default_factory=list)
    history: list[dict[str, Any]] = Field(default_factory=list)
    ui: dict[str, Any] = Field(default_factory=lambda: {"view": "dependency"})

    model_config = {"populate_by_name": True}

    def item(self, key: str) -> PackageItem | None:
        return next((i for i in self.items if i.ref == key), None)

    def by_type(self) -> dict[str, list[PackageItem]]:
        out: dict[str, list[PackageItem]] = {}
        for it in sorted(self.items, key=lambda i: sort_key(i.r)):
            out.setdefault(it.r.type, []).append(it)
        return out

    def dependency_tree(self) -> list[tuple[int, PackageItem, str]]:
        """(depth, item, link) rows: each root, then what it pulled in, then what those pulled in. An item with
        several parents appears under each; items whose parents are not in the package go at the top level."""
        keys = {i.ref for i in self.items}
        children: dict[str, list[tuple[PackageItem, str]]] = {}
        top: list[PackageItem] = []
        for it in self.items:
            parents = [v for v in it.via if v.get("from") in keys and v.get("from") != it.ref]
            if not parents:
                top.append(it)
            for v in parents:
                children.setdefault(v["from"], []).append((it, v.get("kind", "")))
        rows: list[tuple[int, PackageItem, str]] = []

        def walk(it: PackageItem, depth: int, link: str, seen: set[str]) -> None:
            rows.append((depth, it, link))
            if it.ref in seen:
                return
            seen = seen | {it.ref}
            kids = sorted(children.get(it.ref, []), key=lambda x: sort_key(x[0].r))
            for kid, kind in kids:
                walk(kid, depth + 1, kind, seen)

        roots_first = sorted(top, key=lambda i: (i.reason != "selected", sort_key(i.r)))
        for it in roots_first:
            walk(it, 0, "selected" if it.reason == "selected" else "", set())
        return rows

    def log(self, event: str, detail: str = "") -> None:
        self.history.append({"at": now_iso(), "event": event, "detail": detail})


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s[:60] or "package"


class PackageStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def dir(self, pkg_id: str) -> Path:
        return self.root / pkg_id

    def list(self) -> list[Package]:
        out = []
        if not self.root.exists():
            return out
        for p in sorted(self.root.iterdir()):
            f = p / "package.json"
            if f.exists():
                try:
                    out.append(self._read(f))
                except Exception:
                    continue
        return sorted(out, key=lambda k: k.updated, reverse=True)

    def _read(self, f: Path) -> Package:
        return Package.model_validate(json.loads(f.read_text(encoding="utf-8")))

    def load(self, pkg_id: str) -> Package:
        return self._read(self.dir(pkg_id) / "package.json")

    def exists(self, pkg_id: str) -> bool:
        return (self.dir(pkg_id) / "package.json").exists()

    def save(self, pkg: Package) -> None:
        pkg.updated = now_iso()
        atomic_write(self.dir(pkg.id) / "package.json",
                     json.dumps(pkg.model_dump(mode="json", by_alias=True), indent=1, ensure_ascii=False))

    def create(self, name: str, *, source: Endpoint | None = None, target: Endpoint | None = None,
               options: dict[str, Any] | None = None, description: str = "") -> Package:
        base = f"{time.strftime('%Y-%m-%d')}-{slug(name)}"
        pkg_id, n = base, 2
        while self.exists(pkg_id):
            pkg_id, n = f"{base}-{n}", n + 1
        pkg = Package(id=pkg_id, name=name.strip() or pkg_id, description=description,
                      source=source or Endpoint(), target=target or Endpoint(),
                      options=options or {"control": False, "dependencies": True})
        pkg.log("created")
        self.save(pkg)
        return pkg

    def rename(self, pkg: Package, name: str) -> None:
        pkg.name = name.strip() or pkg.name
        pkg.log("renamed", pkg.name)
        self.save(pkg)

    def delete(self, pkg_id: str) -> None:
        d = self.dir(pkg_id)
        if d.exists() and d.parent == self.root:
            shutil.rmtree(d)

    def duplicate(self, pkg: Package, name: str) -> Package:
        new = self.create(name, source=pkg.source, target=pkg.target, options=dict(pkg.options),
                          description=pkg.description)
        src_objs = self.dir(pkg.id) / "objects"
        if src_objs.exists():
            shutil.copytree(src_objs, self.dir(new.id) / "objects")
        new.items = [i.model_copy() for i in pkg.items]
        new.roots = list(pkg.roots)
        new.log("duplicated", f"from {pkg.id}")
        self.save(new)
        return new

    # ------------------------------------------------------------------ items
    def object_path(self, pkg: Package, ref: Ref, suffix: str = ".json") -> Path:
        return self.dir(pkg.id) / "objects" / (rel_path(ref) + suffix)

    def add(self, pkg: Package, entries: list[dict[str, Any]]) -> int:
        """Add or update items. Each entry: {"obj": <source object>, "reason", "via", "result"?: compare dict,
        "target_meta"?}. Saves the frozen copies and the manifest at once. Returns how many were new."""
        new = 0
        for e in entries:
            obj = e["obj"]
            ref = Ref.parse(obj["ref"])
            atomic_write(self.object_path(pkg, ref), json.dumps(obj, indent=1, ensure_ascii=False))
            if obj.get("text") is not None:
                atomic_write(self.object_path(pkg, ref, ".rux" if ref.type == "rules" else ".ti"), obj["text"])
            it = pkg.item(ref.key)
            if it is None:
                it = PackageItem(ref=ref.key)
                pkg.items.append(it)
                new += 1
            it.reason = "selected" if e.get("reason") == "selected" or it.reason == "selected" else "dependency"
            for v in e.get("via", []):
                if v not in it.via:
                    it.via.append(v)
            it.source_hash = body_hash(obj.get("body"))
            it.source_meta = obj.get("meta", {})
            if e.get("target_meta") is not None:
                it.target_meta = e["target_meta"]
            res = e.get("result")
            if res:
                it.status, it.plus, it.minus = res["status"], res.get("plus", 0), res.get("minus", 0)
                it.action = res.get("action", "")
                it.findings = res.get("findings", [])
                it.compared_at = now_iso()
            if it.reason == "selected" and ref.key not in pkg.roots:
                pkg.roots.append(ref.key)
        pkg.log("added", f"{len(entries)} item(s), {new} new")
        self.save(pkg)
        return new

    def remove(self, pkg: Package, keys: list[str]) -> int:
        keys_set = set(keys)
        before = len(pkg.items)
        for it in [i for i in pkg.items if i.ref in keys_set]:
            for suffix in (".json", ".ti", ".rux"):
                p = self.object_path(pkg, it.r, suffix)
                if p.exists():
                    p.unlink()
        pkg.items = [i for i in pkg.items if i.ref not in keys_set]
        pkg.roots = [r for r in pkg.roots if r not in keys_set]
        removed = before - len(pkg.items)
        pkg.log("removed", f"{removed} item(s)")
        self.save(pkg)
        return removed

    def frozen(self, pkg: Package, key: str) -> dict[str, Any] | None:
        p = self.object_path(pkg, Ref.parse(key))
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def set_result(self, pkg: Package, key: str, res: dict[str, Any], target_meta: dict[str, Any] | None = None,
                   *, save: bool = True) -> None:
        it = pkg.item(key)
        if not it:
            return
        it.status, it.plus, it.minus = res["status"], res.get("plus", 0), res.get("minus", 0)
        it.action = res.get("action", "")
        it.findings = res.get("findings", [])
        it.compared_at = now_iso()
        if target_meta is not None:
            it.target_meta = target_meta
        if save:
            self.save(pkg)
