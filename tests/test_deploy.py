"""The deploy writer against the fake TM1: plan (reads only), the write guard, the order, and George's rules
(no member deletes, only new cubes, rules/processes/views overwritten, chores inactive)."""

import pytest

from tm1_migration.compare import engine
from tm1_migration.deploy import writer
from tm1_migration.packages.store import Endpoint, PackageStore
from tm1_migration.tm1.objects import Ref

from conftest import make_conn, make_inventory
from fake_tm1 import FakeTm1, model


@pytest.fixture
def source_fake() -> FakeTm1:
    m = model()
    p = m["dims"]["Product"]["Product"]
    p["elements"]["P3"] = "Numeric"
    p["edges"].append(["Total", "P3", 1])
    p["values"]["P3"] = {"Colour": "Blue"}
    m["dims"]["Region"] = {"Region": {"elements": {"North": "Numeric", "South": "Numeric", "All": "Consolidated"},
                                      "edges": [["All", "North", 1], ["All", "South", 1]], "attrs": {},
                                      "values": {}, "subsets": []}}
    m["cubes"]["Forecast"] = {"dims": ["Region", "Product", "Measure"], "rules": "SKIPCHECK;\n"}
    m["chores"]["Nightly"]["Tasks"].append({"Process": {"Name": "E-Sales Export"}, "Parameters": []})
    return FakeTm1(m)


async def _package(tmp_path, src_inv, refs):
    store = PackageStore(tmp_path / "packages")
    pkg = store.create("Release", source=Endpoint(conn="src", database="SA"),
                       target=Endpoint(conn="tgt", database="Demo"))
    await src_inv.connect()
    store.add(pkg, [{"obj": await src_inv.get(r), "reason": "selected", "via": []} for r in refs])
    return store, pkg


REFS = [Ref.dim("Product"), Ref.dim("Region"), Ref.cube("Forecast"), Ref.cube("Sales"), Ref.cube("Price"),
        Ref.rules("Sales"), Ref.rules("Forecast"), Ref.view("Sales", "Default"), Ref.process("E-Sales Export"),
        Ref.process("D-Sales Load"), Ref.chore("Nightly")]


async def test_plan_reads_only_and_follows_the_rules(tmp_path, src_inv, tgt_inv, target_fake):
    store, pkg = await _package(tmp_path, src_inv, REFS)
    await tgt_inv.connect()
    plan = await writer.build_plan(pkg, store, tgt_inv.c, tgt_inv, writer.Options(), target_name="tgt / Demo")
    assert not target_fake.writes, "a plan never writes"
    by = {i.item: i for i in plan.items}
    assert by[Ref.cube("Sales").key].status == "skip"          # same on Target
    assert by[Ref.cube("Price").key].action == "Blocked"        # dimension order differs: never recreated
    assert by[Ref.cube("Forecast").key].action == "Add"
    whats = [s.what for s in plan.steps]
    order = [Ref.parse(s.item).type for s in plan.steps]
    assert order.index("cube") > max(i for i, t in enumerate(order) if t == "dim")
    assert order.index("rules") > order.index("process")
    assert "Add 1 member(s) to Product:Product: P3 (Numeric)" in whats  # members go in batches
    assert not any(s.method == "DELETE" and "Dimensions" in s.path for s in plan.steps)
    chore = [s for s in plan.steps if s.item == Ref.chore("Nightly").key]
    assert chore[-1].body["Active"] is False


async def test_deploy_needs_allow_deploy(tmp_path, src_inv, tgt_inv, target_fake):
    store, pkg = await _package(tmp_path, src_inv, [Ref.process("E-Sales Export")])
    await tgt_inv.connect()
    plan = await writer.build_plan(pkg, store, tgt_inv.c, tgt_inv, writer.Options(), target_name="t")
    with pytest.raises(PermissionError):
        await writer.run_plan(plan, tgt_inv.c, make_conn("tgt", "Demo"))
    assert not target_fake.writes


async def test_deploy_writes_then_compares_same(tmp_path, src_inv, tgt_inv, target_fake):
    store, pkg = await _package(tmp_path, src_inv, REFS)
    await tgt_inv.connect()
    plan = await writer.build_plan(pkg, store, tgt_inv.c, tgt_inv, writer.Options(), target_name="tgt / Demo")
    conn = make_conn("tgt", "Demo").model_copy(update={"allow_deploy": True})
    await writer.run_plan(plan, tgt_inv.c, conn)
    failed = [(s.what, s.detail) for s in plan.steps if s.status == "failed"]
    assert not failed, failed
    tm = target_fake.m
    prod = tm["dims"]["Product"]["Product"]
    assert "P3" in prod["elements"] and "P9" in prod["elements"]  # added, and the Target-only member kept
    assert prod["values"]["P3"] == {"Colour": "Blue"}
    assert tm["cubes"]["Forecast"]["dims"] == ["Region", "Product", "Measure"]
    assert tm["cubes"]["Price"]["dims"] == ["Measure", "Product"]  # blocked cube untouched
    assert "Units" in tm["cubes"]["Sales"]["rules"]
    assert tm["chores"]["Nightly"]["Active"] is False
    assert not any(w[0] == "DELETE" and w[1].startswith("Dimensions") and "Subsets" not in w[1]
                   for w in target_fake.writes)
    assert not any("SaveDataAll" in w[1] for w in target_fake.writes)

    folder = writer.save_run(plan, tmp_path / "deploys" / "r1", dry_run=False)
    assert (folder / "plan.json").exists() and (folder / "deploy-log-r1.xlsx").exists()
    assert (folder / "backup" / "rules" / "Sales.json").exists()  # what the Target had before

    # compare again: everything deployed is now the same
    await tgt_inv.connect()  # the new objects' names
    for ref in (Ref.dim("Region"), Ref.cube("Forecast"), Ref.rules("Sales"), Ref.process("E-Sales Export"),
                Ref.view("Sales", "Default")):
        res = engine.compare(ref, store.frozen(pkg, ref.key), await tgt_inv.get(ref, fresh=True))
        assert res.status == "Same", (ref.key, res.findings)


async def test_unnamed_static_view_selection_is_skipped_with_a_reason(tmp_path, tgt_inv):
    m = model()
    m["views"]["Sales"].append({"@odata.type": "#ibm.tm1.api.v1.NativeView", "Name": "Hand",
                                "Columns": [{"Subset": {"Name": None, "Expression": None, "Hierarchy": {
                                    "Name": "Product", "Dimension": {"Name": "Product"}}}}],
                                "Rows": [], "Titles": []})
    src = make_inventory(FakeTm1(m), tmp_path / "s2", "src2", "SA")
    store, pkg = await _package(tmp_path, src, [Ref.view("Sales", "Hand")])
    await tgt_inv.connect()
    plan = await writer.build_plan(pkg, store, tgt_inv.c, tgt_inv, writer.Options(), target_name="t")
    ip = plan.items[0]
    assert ip.status == "skip" and "unnamed static selection" in ip.reason


async def test_members_go_in_before_attributes_on_an_empty_target_dimension(tmp_path, tgt_inv, target_fake):
    m = model()
    m["dims"]["Country"] = {"Country": {"elements": {"ZA": "Numeric", "DE": "Numeric"}, "edges": [],
                                        "attrs": {"Name": "String", "Broken": "String"},
                                        "values": {"ZA": {"Name": "South Africa"}}, "subsets": []}}
    target_fake.m["dims"]["Country"] = {"Country": {"elements": {}, "edges": [], "attrs": {}, "values": {},
                                                    "subsets": []}}
    src = make_inventory(FakeTm1(m), tmp_path / "s3", "src3", "SA")
    store, pkg = await _package(tmp_path, src, [Ref.dim("Country")])
    await tgt_inv.connect()
    plan = await writer.build_plan(pkg, store, tgt_inv.c, tgt_inv, writer.Options(), target_name="t")
    kinds = [s.what.split()[2] for s in plan.steps]
    assert kinds.index("attribute(s)") > max(i for i, k in enumerate(kinds) if k == "member(s)")
    assert [len(s.body) for s in plan.steps if "member(s)" in s.what] == [2]  # one call for both members
    await writer.run_plan(plan, tgt_inv.c, make_conn("tgt", "Demo").model_copy(update={"allow_deploy": True}))
    tc = target_fake.m["dims"]["Country"]["Country"]
    assert set(tc["elements"]) == {"ZA", "DE"} and "Name" in tc["attrs"]
    # the broken attribute fails, and only the attribute values wait on it; the members are in
    att = [s for s in plan.steps if "attribute(s)" in s.what]
    assert [s.status for s in att] == ["failed"] and "1 added" in att[0].detail and "Broken" in att[0].detail
    assert all(s.status == "skipped" for s in plan.steps if "attribute value" in s.what)
    assert plan.items[0].status == "failed"


async def test_logs_are_named_by_time_and_listed(tmp_path, src_inv, tgt_inv):
    store, pkg = await _package(tmp_path, src_inv, [Ref.process("E-Sales Export")])
    await tgt_inv.connect()
    plan = await writer.build_plan(pkg, store, tgt_inv.c, tgt_inv, writer.Options(), target_name="t")
    folder = writer.save_run(plan, writer.run_dir(tmp_path / "deploys", pkg.id), dry_run=True)
    runs = writer.list_runs(tmp_path / "deploys", pkg.id)
    assert runs and runs[0]["dry_run"] and runs[0]["log"].name == writer.log_name(folder, True)
    assert writer.log_name(type(folder)("20261216-123624"), False) == "deploy-log-20261216T123624Z.xlsx"


async def test_only_ticked_items_are_planned(tmp_path, src_inv, tgt_inv):
    store, pkg = await _package(tmp_path, src_inv, REFS)
    await tgt_inv.connect()
    plan = await writer.build_plan(pkg, store, tgt_inv.c, tgt_inv, writer.Options(), target_name="t",
                                   only={Ref.process("E-Sales Export").key})
    assert [i.item for i in plan.items] == [Ref.process("E-Sales Export").key]
    assert {s.item for s in plan.steps} == {Ref.process("E-Sales Export").key}


def test_members_are_sent_in_batches_of_5000():
    rows = [{"Name": f"E{i}", "Type": "Numeric"} for i in range(12_001)]
    steps = writer._batches("dim:Big", rows, "member(s)", "Big:Big", "Dimensions('Big')/Hierarchies('Big')/Elements",
                            lambda x: x["Name"])
    assert [len(s.body) for s in steps] == [5000, 5000, 2001]
    assert steps[0].what.startswith("Add 5,000 member(s) to Big:Big (batch 1 of 3): E0, E1")


async def test_cancel_stops_before_the_next_call(tmp_path, src_inv, tgt_inv, target_fake):
    store, pkg = await _package(tmp_path, src_inv, REFS)
    await tgt_inv.connect()
    plan = await writer.build_plan(pkg, store, tgt_inv.c, tgt_inv, writer.Options(), target_name="t")
    sent = {"n": 0}

    def progress(done, total, what):
        sent["n"] = done

    conn = make_conn("tgt", "Demo").model_copy(update={"allow_deploy": True})
    await writer.run_plan(plan, tgt_inv.c, conn, progress=progress, cancelled=lambda: sent["n"] >= 3)
    statuses = [s.status for s in plan.steps if s.method != "NOTE"]
    assert statuses[:3] == ["done"] * 3 and set(statuses[3:]) == {"cancelled"}
    assert len(target_fake.writes) == 3
    assert any(i.status == "cancelled" for i in plan.items)


async def test_plan_can_be_cancelled_and_reads_only(tmp_path, src_inv, tgt_inv, target_fake):
    store, pkg = await _package(tmp_path, src_inv, REFS)
    await tgt_inv.connect()
    with pytest.raises(writer.PlanCancelled):
        await writer.build_plan(pkg, store, tgt_inv.c, tgt_inv, writer.Options(), target_name="t",
                                cancelled=lambda: True)
    assert not target_fake.writes


async def test_subset_existence_is_read_live_not_from_a_stale_missing_marker(tmp_path, source_fake, src_inv,
                                                                             tgt_inv, target_fake):
    new = {"Name": "Default", "Expression": "{TM1SUBSETALL([Product])}"}
    source_fake.m["dims"]["Product"]["Product"]["subsets"].append(new)
    sref = Ref.subset("Product", "Product", "Default")
    store, pkg = await _package(tmp_path, src_inv, [Ref.dim("Product"), sref])
    await tgt_inv.connect()
    assert await tgt_inv.get(sref) is None  # read once while missing: cached as missing
    target_fake.m["dims"]["Product"]["Product"]["subsets"].append(dict(new))  # someone creates it on the Target
    plan = await writer.build_plan(pkg, store, tgt_inv.c, tgt_inv, writer.Options(), target_name="t")
    ip = plan.item(sref.key)
    assert ip.status == "skip" and ip.reason == "Same on the Target", ip


async def test_a_create_that_hits_an_existing_object_overwrites_it(tmp_path, source_fake, src_inv, tgt_inv,
                                                                   target_fake):
    source_fake.m["dims"]["Product"]["Product"]["subsets"].append({"Name": "Default", "Expression": "{[Product].[P1]}"})
    sref = Ref.subset("Product", "Product", "Default")
    store, pkg = await _package(tmp_path, src_inv, [sref])
    await tgt_inv.connect()
    plan = await writer.build_plan(pkg, store, tgt_inv.c, tgt_inv, writer.Options(), target_name="t")
    assert plan.steps[0].method == "POST"
    # created on the Target between the plan and the deploy
    target_fake.m["dims"]["Product"]["Product"]["subsets"].append({"Name": "Default", "Expression": "{[Product].[P2]}"})
    await writer.run_plan(plan, tgt_inv.c, make_conn("tgt", "Demo").model_copy(update={"allow_deploy": True}))
    assert plan.steps[0].status == "done" and "overwritten instead" in plan.steps[0].detail
    one = next(x for x in target_fake.m["dims"]["Product"]["Product"]["subsets"] if x["Name"] == "Default")
    assert one["Expression"] == "{[Product].[P1]}"


async def test_needed_objects_in_the_package_are_added_and_missing_ones_stop_the_item(tmp_path, source_fake,
                                                                                     src_inv, tgt_inv):
    m = source_fake.m
    m["cubes"]["Orphan"] = {"dims": ["Nowhere", "Measure"], "rules": ""}
    m["dims"]["Nowhere"] = {"Nowhere": {"elements": {"X": "Numeric"}, "edges": [], "attrs": {}, "values": {},
                                        "subsets": []}}
    m["dims"]["}CubeDrillString"] = {"}CubeDrillString": {"elements": {"x": "String"}, "edges": [], "attrs": {},
                                                          "values": {}, "subsets": []}}
    m["cubes"]["}CubeDrill_Forecast"] = {"dims": ["Region", "Product", "Measure", "}CubeDrillString"], "rules": ""}
    store, pkg = await _package(tmp_path, src_inv, [Ref.dim("Region"), Ref.cube("Forecast"), Ref.rules("Forecast"),
                                                    Ref.cube("Orphan"), Ref.cube("}CubeDrill_Forecast")])
    await tgt_inv.connect()
    only = {Ref.rules("Forecast").key, Ref.cube("Orphan").key, Ref.cube("}CubeDrill_Forecast").key}
    plan = await writer.build_plan(pkg, store, tgt_inv.c, tgt_inv, writer.Options(), target_name="t", only=only)
    by = {i.item: i for i in plan.items}
    # rules need the cube, the cube needs Region: both added, though not ticked
    assert by[Ref.cube("Forecast").key].status == "deploy"
    assert by[Ref.dim("Region").key].status == "deploy"
    assert by[Ref.dim("Region").key].findings[0].startswith("Added to this deploy: ")
    assert by[Ref.rules("Forecast").key].status == "deploy"
    # a dimension that is neither on the Target nor in the package stops the cube
    assert by[Ref.cube("Orphan").key].status == "skip"
    assert "Dimension Nowhere" in by[Ref.cube("Orphan").key].reason and "not in the package" in \
        by[Ref.cube("Orphan").key].reason
    # a control dimension only TM1 makes
    assert "}CubeDrillString" in by[Ref.cube("}CubeDrill_Forecast").key].reason
    assert "TM1 makes it itself" in by[Ref.cube("}CubeDrill_Forecast").key].reason
    kinds = [Ref.parse(s.item).type for s in plan.steps]
    assert kinds.index("dim") < kinds.index("cube") < kinds.index("rules")


def test_compare_marks_what_a_row_needs_on_the_target():
    from tm1_migration.compare import workflow

    class Tgt:
        def exists(self, ref):
            return {"dim:measure": True, "dim:nowhere": False}.get(ref.key.lower())

    cube = workflow.Row(Ref.cube("Forecast"), result=engine.Result("New", action="Add"))
    region = workflow.Row(Ref.dim("Region"), result=engine.Result("New", action="Add"))
    workflow.mark_needs([cube, region], {cube.key: {"Dimensions": ["Region", "Measure", "Nowhere"]}}, Tgt())
    assert cube.needs == [Ref.dim("Region"), Ref.dim("Nowhere")]
    texts = [f.text for f in cube.result.findings]
    assert texts[0].startswith("Needs Dimension Nowhere, which is not on the Target and not in this list")
    assert any(t.startswith("Needs Dimension Region, which is not on the Target: it must be deployed") for t in texts)


async def test_refused_attribute_batch_is_split_and_the_bad_cell_named(tmp_path, tgt_inv, target_fake):
    m = model()
    vals = {f"E{i}": {"Name": f"Name {i}"} for i in range(9)}
    vals["E4"] = {"Name": "BAD"}
    m["dims"]["Wide"] = {"Wide": {"elements": {f"E{i}": "Numeric" for i in range(9)}, "edges": [],
                                  "attrs": {"Name": "String"}, "values": vals, "subsets": []}}
    src = make_inventory(FakeTm1(m), tmp_path / "s4", "src4", "SA")
    store, pkg = await _package(tmp_path, src, [Ref.dim("Wide")])
    await tgt_inv.connect()
    plan = await writer.build_plan(pkg, store, tgt_inv.c, tgt_inv, writer.Options(), target_name="t")
    plan.run_id, plan.user, plan.source = "20261216-101010", "george (TM1 user g)", "src / SA"
    await writer.run_plan(plan, tgt_inv.c, make_conn("tgt", "Demo").model_copy(update={"allow_deploy": True}))
    step = next(s for s in plan.steps if "attribute value" in s.what)
    assert step.status == "failed" and "8 of 9 written" in step.detail and "E4 / Name = 'BAD'" in step.detail
    assert len(target_fake.m["dims"]["Wide"]["Wide"]["values"]) == 8
    assert step.at.endswith("Z") and step.code == 400
    # the audit log
    from openpyxl import load_workbook

    path = writer.write_log_xlsx(plan, tmp_path / "log.xlsx", dry_run=False)
    wb = load_workbook(path)
    assert [c.value for c in wb["Calls"][1]][:4] == ["Run id", "#", "Time (UTC)", "Run by"]
    run = {r[0].value: r[1].value for r in wb["Run"].iter_rows()}
    assert run["Run by"] == "george (TM1 user g)" and run["Started (UTC)"].endswith("Z")
    assert run["Logged (UTC)"] == "2026-12-16T10:10:10Z"
    assert wb.sheetnames == ["Calls", "Items", "Run"] and wb.active.title == "Calls"
    assert [c.value for c in wb["Items"][1]][:3] == ["Run id", "Time (UTC)", "Run by"]


def test_calculated_attributes_come_from_the_rule_areas():
    names = {"customertype": "Customer Type", "caption": "Caption", "region": "Region"}
    acube = "}ElementAttributes_Customer"
    rules = ("# derived\n['}ElementAttributes_Customer':'Customer Type'] = S:ATTRS('_S-Customer', !Customer, "
             "'Customer Type');\n['Caption'] = S: !Customer;\nFEEDERS;\n['Region'] => ['Caption'];\n")
    assert writer.calculated_attrs([rules], acube, names) == {"Customer Type", "Caption"}
    assert writer.calculated_attrs(["[] = S:'x';"], acube, names) == set(names.values())
    assert writer.calculated_attrs(["['Customer':'C1'] = S:'x';"], acube, names) == set(names.values())
    assert writer.calculated_attrs(["", "SKIPCHECK;"], acube, names) == set()


async def test_values_of_rule_calculated_attributes_are_not_written(tmp_path, tgt_inv, target_fake):
    m = model()
    m["dims"]["Wide"] = {"Wide": {"elements": {"E1": "Numeric", "E2": "Numeric"}, "edges": [],
                                  "attrs": {"Name": "String", "Code": "String"},
                                  "values": {"E1": {"Name": "One", "Code": "1"}, "E2": {"Name": "Two", "Code": "2"}},
                                  "subsets": []}}
    src = make_inventory(FakeTm1(m), tmp_path / "s5", "src5", "SA")
    store, pkg = await _package(tmp_path, src, [Ref.dim("Wide")])
    await tgt_inv.connect()
    import tm1_migration.deploy.writer as w

    async def calc(d, src_obj, pkg_, store_, inv):
        return w.calculated_attrs(["['Code'] = S: !Wide;"], "}ElementAttributes_" + d,
                                  {"name": "Name", "code": "Code"})

    orig = w._calculated_attrs
    w._calculated_attrs = calc
    try:
        plan = await writer.build_plan(pkg, store, tgt_inv.c, tgt_inv, writer.Options(), target_name="t")
    finally:
        w._calculated_attrs = orig
    step = next(s for s in plan.steps if "attribute value" in s.what)
    assert len(step.body) == 2 and all("'Name'" in u["Cells"][0]["Tuple@odata.bind"][1] for u in step.body)
    assert any("calculated by rules" in f and "Code" in f for f in plan.items[0].findings)


async def test_target_rules_on_the_attribute_cube_are_read(tmp_path, src_inv, tgt_inv, target_fake):
    target_fake.m["cubes"]["}ElementAttributes_Product"] = {
        "dims": ["Product", "}ElementAttributes_Product"], "rules": "['Colour'] = S:'Grey';"}
    store, pkg = await _package(tmp_path, src_inv, [Ref.dim("Product")])
    await tgt_inv.connect()
    plan = await writer.build_plan(pkg, store, tgt_inv.c, tgt_inv, writer.Options(), target_name="t")
    assert not any("'Colour'" in str(s.body) for s in plan.steps if "attribute value" in s.what)
    assert any("calculated by rules" in f and "Colour" in f for f in plan.items[0].findings)


async def test_attribute_dimensions_are_left_to_tm1():
    with pytest.raises(writer._Cannot, match="Created by TM1"):
        await writer._steps(Ref.dim("}ElementAttributes_Product"), {"body": {"Hierarchies": {}}}, None, "Add",
                            None, writer.Options(), set())


async def test_a_title_without_a_saved_selection_gets_one(tmp_path, source_fake, src_inv, tgt_inv, target_fake):
    title = {"Subset": {"Name": "All", "Hierarchy": {"Name": "Product", "Dimension": {"Name": "Product"}}}}
    view = {"@odata.type": "#ibm.tm1.api.v1.NativeView", "Name": "Titled",
            "Columns": [{"Subset": {"Name": "All", "Hierarchy": {"Name": "Product", "Dimension": {"Name": "Product"}}}}],
            "Rows": [], "Titles": [{**title, "Selected": {"Name": "P2"}}]}
    source_fake.m["views"]["Sales"].append(view)
    store, pkg = await _package(tmp_path, src_inv, [Ref.view("Sales", "Titled")])
    frozen = store.frozen(pkg, Ref.view("Sales", "Titled").key)
    assert frozen["body"]["Titles"][0]["Selected"] == "P2"  # read with the view now
    # a copy saved before the selection was read: taken from the Source's view when planning
    del frozen["body"]["Titles"][0]["Selected"]
    store.add(pkg, [{"obj": frozen, "reason": "selected", "via": []}])
    await tgt_inv.connect()
    plan = await writer.build_plan(pkg, store, tgt_inv.c, tgt_inv, writer.Options(), target_name="t",
                                   source=src_inv.c)
    step = next(s for s in plan.steps if "view" in s.what)
    assert step.body["Titles"][0]["Selected@odata.bind"].endswith("Elements('P2')")
    assert any("selected element P2 (as on the Source)" in f for f in plan.items[0].findings)
    await writer.run_plan(plan, tgt_inv.c, make_conn("tgt", "Demo").model_copy(update={"allow_deploy": True}))
    assert step.status == "done"
