"""End to end without the UI: read Source through the cache, discover dependencies, compare with Target, package."""

from tm1_migration.compare import workflow
from tm1_migration.deps import graph
from tm1_migration.packages.store import Endpoint, PackageStore
from tm1_migration.tm1.objects import Ref


async def test_cube_dependencies_and_compare(src_inv, tgt_inv, tmp_path):
    await src_inv.connect()
    await tgt_inv.connect()
    assert src_inv.ts_props["cube"] == ["LastSchemaUpdate", "LastDataUpdate"]
    assert "Sales" in src_inv.name_list("cube")
    assert "}ElementAttributes_Product" not in src_inv.name_list("cube")

    opts = graph.Options(control=True, dependencies=True)
    rows, res = await workflow.discover_rows(src_inv, [Ref.cube("Sales")], opts, graph.ProcessIndex(),
                                             resolve_cells=True)
    keys = {r.ref.key for r in rows if not r.unresolved}
    want = [Ref.cube("Sales"), Ref.dim("Product"), Ref.dim("Year"), Ref.dim("Measure"), Ref.rules("Sales"),
            Ref.view("Sales", "Default"), Ref.subset("Product", "Product", "All"), Ref.cube("Price"),
            Ref.cube("Report"), Ref.process("D-Sales Load"), Ref.cube("}ElementAttributes_Product"),
            Ref.dim("}ElementAttributes_Product")]
    for r in want:
        assert r.key in keys, r
    # E-Sales Export reads Sales only through a config cell, found when cells are resolved
    exp = next(r for r in rows if r.ref == Ref.process("E-Sales Export"))
    assert exp.confidence == "lookup"
    dsl = next(r for r in rows if r.ref == Ref.process("D-Sales Load"))
    assert dsl.confidence == "default" and "writes" in dsl.link
    # rules reference Price (DB) and Report (feeder), one level only: Price's own processes are not listed
    assert Ref.process("Z-Scratch").key not in keys

    await workflow.compare_rows(rows, src_inv, tgt_inv)
    status = {r.ref.key: r.status for r in rows if not r.unresolved}
    assert status[Ref.cube("Sales").key] == "Same"
    assert status[Ref.rules("Sales").key] == "Differs"
    assert status[Ref.view("Sales", "Default").key] == "New"
    assert status[Ref.process("E-Sales Export").key] == "New"
    assert status[Ref.dim("Year").key] == "Same"
    assert status[Ref.cube("Price").key] == "Blocker"
    prod = next(r for r in rows if r.ref == Ref.dim("Product"))
    assert prod.status == "Same"  # P9 only on Target: nothing to deploy, but reported
    assert any("only on Target" in f.text for f in prod.result.findings)
    rules = next(r for r in rows if r.ref == Ref.rules("Sales"))
    assert rules.result.plus > 0 and rules.result.minus > 0
    sales = next(r for r in rows if r.ref == Ref.cube("Sales"))
    assert workflow.last_updated(sales.source_meta).startswith("2026-12-01")

    # package: add, reload, two views, remove
    store = PackageStore(tmp_path / "packages")
    pkg = store.create("Sales release", source=Endpoint(conn="src", database="SA"),
                       target=Endpoint(conn="tgt", database="Demo"))
    entries = []
    for r in rows:
        if r.unresolved or not workflow.default_ticked(r):
            continue
        entries.append({"obj": await src_inv.get(r.ref), "reason": "selected" if r.root else "dependency",
                        "via": r.via, "result": r.result.as_dict(), "target_meta": r.target_meta})
    store.add(pkg, entries)
    again = store.load(pkg.id)
    assert {i.ref for i in again.items} == {e["obj"]["ref"] for e in entries}
    tree = again.dependency_tree()
    assert tree and all(d >= 0 for d, _, _ in tree)
    assert (store.dir(pkg.id) / "objects" / "rules" / "Sales.rux").exists()
    from openpyxl import load_workbook

    from tm1_migration.report.xlsx import write_package_report
    xl = write_package_report(again, tmp_path / "report.xlsx")
    wb = load_workbook(xl)
    assert {"Items", "By type", "Findings", "History"} <= set(wb.sheetnames)
    n_findings = sum(len(i.findings) for i in again.items)
    assert wb["Findings"].max_row == n_findings + 1  # one row per finding, under a header
    assert wb["Items"].max_row > len(entries) // 2
    store.remove(again, [Ref.rules("Sales").key])
    assert store.load(pkg.id).item(Ref.rules("Sales").key) is None


async def test_cache_is_reused(src_inv, source_fake):
    await src_inv.connect()
    await src_inv.get(Ref.cube("Sales"))
    n = len(source_fake.calls)
    await src_inv.get(Ref.cube("Sales"))
    await src_inv.get(Ref.rules("Sales"))
    assert len(source_fake.calls) == n  # timestamps unchanged: served from disk
    source_fake.m["cubes"]["Sales"]["LastSchemaUpdate"] = "2026-12-15T09:00:00Z"
    await src_inv.connect()
    await src_inv.get(Ref.cube("Sales"))
    assert any("Cubes('Sales')" in c for c in source_fake.calls[n:])
    path = src_inv.cache.path_for(Ref.process("D-Sales Load"), ".ti")
    await src_inv.get(Ref.process("D-Sales Load"))
    assert path.exists() and "#SECTION Prolog" in path.read_text()


async def test_rules_listed_and_compared_on_their_own(src_inv, tgt_inv, source_fake):
    source_fake.m["filter_rules"] = True  # this server filters on Rules; the target falls back to reading them
    await src_inv.connect()
    await tgt_inv.connect()
    assert src_inv.name_list("rules") == ["Sales"] == tgt_inv.name_list("rules")
    rows, _ = await workflow.discover_rows(src_inv, [Ref.rules("Sales")], graph.Options(), graph.ProcessIndex())
    keys = {r.ref.key for r in rows if not r.unresolved}
    assert {Ref.rules("Sales").key, Ref.cube("Sales").key, Ref.cube("Price").key} <= keys
    await workflow.compare_rows(rows, src_inv, tgt_inv)
    assert next(r for r in rows if r.ref == Ref.rules("Sales")).status == "Differs"


async def test_dependencies_off_lists_only_what_was_picked(src_inv):
    await src_inv.connect()
    roots = [Ref.rules("Sales"), Ref.cube("Sales"), Ref.process("D-Sales Load")]
    rows, _ = await workflow.discover_rows(src_inv, roots, graph.Options(dependencies=False), graph.ProcessIndex())
    assert {r.ref.key for r in rows} == {r.key for r in roots}
    assert not any(r.unresolved for r in rows)
    rows, _ = await workflow.discover_rows(src_inv, [Ref.cube("Sales")], graph.Options(dependencies=False,
                                                                                         control=True),
                                           graph.ProcessIndex())
    assert {r.ref.key for r in rows} == {Ref.cube("Sales").key}  # no }CellSecurity_Sales etc. in the fake model


def test_compare_dependency_order_matches_the_deploy_tab():
    from tm1_migration.compare.workflow import Row
    from tm1_migration.packages.store import Package, PackageItem
    from tm1_migration.tm1.objects import Ref as R
    from tm1_migration.ui.compare_page import order_rows

    cube, dim, attr = R.cube("_S-Email"), R.dim("_S-Email-Measures"), R.dim("}ElementAttributes__S-Email-Measures")
    proc, rules, view = R.process("_S-System-Email Send"), R.rules("_S-Email"), R.view("_S-Email", "Default")
    links = {dim: (cube, "dimension"), attr: (dim, "control"), proc: (cube, "reads"), rules: (cube, "rules"),
             view: (cube, "view")}
    order = [proc, rules, attr, view, dim]  # the order they were found in, scrambled
    rows = [Row(cube, [{"kind": "selected"}], root=True)] + [
        Row(r, [{"from": links[r][0].key, "kind": links[r][1]}]) for r in order]
    got = [(d, r.ref.key, k) for d, r, k in order_rows(rows, "dependency")]
    pkg = Package(id="p", name="p", items=[PackageItem(ref=cube.key, reason="selected")] + [
        PackageItem(ref=r.key, reason="dependency", via=[{"from": links[r][0].key, "kind": links[r][1]}])
        for r in order])
    want = [(d, it.ref, link) for d, it, link in pkg.dependency_tree()]
    assert got == want
    assert got[0] == (0, cube.key, "selected") and got[1][1] == dim.key


def test_package_picker_shows_the_object_count(tmp_path):
    from types import SimpleNamespace

    from tm1_migration.packages.store import PackageItem, PackageStore
    from tm1_migration.ui.compare_page import _pkg_options

    store = PackageStore(tmp_path)
    pkg = store.create("Email Send")
    pkg.items = [PackageItem(ref="cube:_S-Email"), PackageItem(ref="dim:_S-Email-Measures")]
    store.save(pkg)
    assert _pkg_options(SimpleNamespace(packages=store)) == {pkg.id: "Email Send (2 objects)"}
