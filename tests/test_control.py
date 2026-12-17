"""Control objects a cube or dimension brings along (George's list, 2026-12-16), and deploy actions."""

from tm1_migration.compare import engine, workflow
from tm1_migration.deps import graph
from tm1_migration.tm1.objects import Ref


def proc(name):
    return {"Name": name, "PrologProcedure": "", "MetadataProcedure": "", "DataProcedure": "", "EpilogProcedure": "",
            "Parameters": [], "Variables": [], "DataSource": {"Type": "None"}}


def add_control_objects(m):
    cubes, dims, procs = m["cubes"], m["dims"], m["processes"]
    cubes["}CellSecurity_Sales"] = {"dims": ["Product", "}Groups"], "rules": "['Admin'] = S: 'WRITE';"}
    cubes["}PickList_Sales"] = {"dims": ["Product", "Year", "Measure", "}PickList"], "rules": ""}
    cubes["}CubeDrill_Sales"] = {"dims": ["Product", "Year", "Measure", "}CubeDrillString"],
                                 "rules": "['Revenue'] = S: 'Sales Detail';"}
    cubes["}SecurityOverlayGlobal_Sales"] = {"dims": ["Year", "}SecurityOverlay"], "rules": ""}
    cubes["}PickList_}ElementAttributes_Product"] = {"dims": ["Product", "}ElementAttributes_Product", "}PickList"],
                                                     "rules": ""}
    cubes["}Drill_Sales"] = {"dims": ["Product"], "rules": ""}  # the old wrong name must not be picked up
    for d in ("}Groups", "}PickList", "}CubeDrillString", "}SecurityOverlay"):
        dims[d] = {d: {"elements": {"x": "String"}, "edges": [], "attrs": {}, "values": {}, "subsets": []}}
    for p in ("}Drill_Sales Detail", "}Drill_Sales Lines", "}Drill_Other"):
        procs[p] = proc(p)
    m["cells"][("}CubeDrill_Sales", ("P1", "2026", "Units", "x"))] = "Sales Lines"
    m["filter_rules"] = True


async def test_cube_brings_all_its_control_objects(src_inv, source_fake):
    add_control_objects(source_fake.m)
    await src_inv.connect()
    rows, res = await workflow.discover_rows(src_inv, [Ref.cube("Sales")], graph.Options(control=True),
                                             graph.ProcessIndex())
    keys = {r.ref.key for r in rows if not r.unresolved}
    for name in ("}CellSecurity_Sales", "}PickList_Sales", "}CubeDrill_Sales", "}SecurityOverlayGlobal_Sales",
                 "}PickList_}ElementAttributes_Product", "}ElementAttributes_Product"):
        assert Ref.cube(name).key in keys, name
    assert Ref.cube("}Drill_Sales").key not in keys
    assert Ref.rules("}CellSecurity_Sales").key in keys and Ref.rules("}CubeDrill_Sales").key in keys
    assert Ref.dim("}SecurityOverlay").key in keys
    # drill processes: one named in the }CubeDrill_ rules, one held in its cells; not an unrelated drill
    assert Ref.process("}Drill_Sales Detail").key in keys
    assert Ref.process("}Drill_Sales Lines").key in keys
    assert Ref.process("}Drill_Other").key not in keys
    assert not res.errors


async def test_control_objects_stay_out_when_the_switch_is_off(src_inv, source_fake):
    add_control_objects(source_fake.m)
    await src_inv.connect()
    rows, _ = await workflow.discover_rows(src_inv, [Ref.cube("Sales")], graph.Options(control=False),
                                           graph.ProcessIndex())
    assert not any(r.ref.is_control for r in rows if not r.unresolved)


def obj(ref, body):
    return {"ref": ref.key, "body": body, "meta": {}}


def test_view_and_subset_type_changes_are_named_and_replaced():
    v = Ref.view("Sales", "Input")
    res = engine.compare(v, obj(v, {"Type": "Native", "Columns": []}), obj(v, {"Type": "MDX", "MDX": "SELECT"}))
    assert res.action == "Replace" and "View type changed: MDX on Target, Native on Source" in res.summary
    s = Ref.subset("Product", "Product", "Two")
    res = engine.compare(s, obj(s, {"Expression": "{[Product].[P1]}"}), obj(s, {"Expression": None,
                                                                                "Elements": ["P1"]}))
    assert res.action == "Replace" and "Subset type changed: static on Target, dynamic on Source" in res.summary
    res = engine.compare(s, obj(s, {"Expression": None, "Elements": ["P1"]}),
                         obj(s, {"Expression": None, "Elements": ["P2"]}))
    assert res.action == "Overwrite" and "type changed" not in res.summary


def test_deploy_actions_follow_the_migration_rules():
    c = Ref.cube("Sales")
    assert engine.compare(c, obj(c, {"Dimensions": ["A"]}), None).action == "Add"
    assert engine.compare(c, obj(c, {"Dimensions": ["A"]}), obj(c, {"Dimensions": ["a"]})).action == "Skip"
    blocked = engine.compare(c, obj(c, {"Dimensions": ["A", "B"]}), obj(c, {"Dimensions": ["A"]}))
    assert blocked.action == "Blocked" and "later phase" in blocked.summary
    r = Ref.rules("Sales")
    assert engine.compare(r, obj(r, {"Rules": "a"}), obj(r, {"Rules": "b"})).action == "Overwrite"
    p = Ref.process("P")
    assert engine.compare(p, obj(p, {"PrologProcedure": "a"}), obj(p, {"PrologProcedure": "b"})).action == "Overwrite"
