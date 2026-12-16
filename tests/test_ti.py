"""TI static analysis: one snippet per pattern we see in real models.

Each case lists the references we expect as (action, type, name, confidence). The check is that
every expected reference is found; `absent` lists names that must NOT be reported.
"""

import pytest

from tm1_migration.deps.ti import analyse, tokenize


def body(prolog="", data="", epilog="", metadata="", params=None, variables=None, ds=None, name="P"):
    return {"Name": name, "PrologProcedure": prolog, "MetadataProcedure": metadata, "DataProcedure": data,
            "EpilogProcedure": epilog, "Parameters": params or [], "Variables": variables or [],
            "DataSource": ds or {"Type": "None"}}


def refs(b, lookups=None):
    return {(r.action, r.obj_type, r.template, r.confidence) for r in analyse(b, lookups).refs}


P = lambda n, v="": {"Name": n, "Value": v, "Type": "String"}  # noqa: E731

CASES = [
    ("literal cellputn", body("CellPutN(1, 'Sales', 'A', 'B');"), {("writes", "cube", "Sales", "exact")}, []),
    ("literal cellputs", body("CellPutS('x', 'Sys Config', 'A');"), {("writes", "cube", "Sys Config", "exact")}, []),
    ("cellgetn reads", body("v = CellGetN('Rates', 'USD');"), {("reads", "cube", "Rates", "exact")}, []),
    ("increment", body("CellIncrementN(1, 'Sales', 'A');"), {("writes", "cube", "Sales", "exact")}, []),
    ("variable", body("sCube = 'Sales'; CellPutN(1, sCube, 'A');"), {("writes", "cube", "Sales", "exact")}, []),
    ("variable case-insensitive", body("SCUBE = 'Sales'; CellPutN(1, scube, 'A');"),
     {("writes", "cube", "Sales", "exact")}, []),
    ("concat", body("sCube = 'Sales' | ' ' | 'Plan'; CubeClearData(sCube);"),
     {("writes", "cube", "Sales Plan", "exact")}, []),
    ("param default", body("CubeClearData(pCube);", params=[P("pCube", "Sales")]),
     {("writes", "cube", "Sales", "default")}, []),
    ("param no default", body("CubeClearData(pCube);", params=[P("pCube")]),
     {("writes", "cube", "*", "unresolved")}, []),
    ("param prefix pattern", body("CubeClearData('Sales ' | pVersion);", params=[P("pVersion")]),
     {("writes", "cube", "Sales *", "pattern")}, []),
    ("if branches merge", body("sCube = 'A';\nIF (p @= 'x');\n  sCube = 'B';\nENDIF;\nCubeClearData(sCube);",
                               params=[P("p")]),
     {("writes", "cube", "A", "exact"), ("writes", "cube", "B", "exact")}, []),
    ("else branch", body("IF (p @= 'x');\n sD = 'D1';\nELSE;\n sD = 'D2';\nENDIF;\nDimensionElementInsert(sD, '', 'e', 'N');",
                         params=[P("p")]),
     {("writes", "dim", "D2", "exact")}, []),
    ("reassign outside if replaces", body("sCube = 'A'; sCube = 'B'; CubeClearData(sCube);"),
     {("writes", "cube", "B", "exact")}, ["A"]),
    ("expand", body("sCube.GL = 'General Ledger'; CubeClearData(Expand('%sCube.GL%'));"),
     {("writes", "cube", "General Ledger", "exact")}, []),
    ("expand with text", body("sV = 'Plan'; CubeClearData(Expand('Sales %sV%'));"),
     {("writes", "cube", "Sales Plan", "exact")}, []),
    ("subst fixed", body("s = 'Sales Plan'; CubeClearData(SUBST(s, 1, 5));"), {("writes", "cube", "Sales", "exact")}, []),
    ("subst caller", body("sP = GetProcessName(); sP = 'D-Sales Load-Caller'; "
                          "ExecuteProcess(SUBST(sP, 1, LONG(sP) - 7));", name="D-Sales Load-Caller"),
     {("calls", "process", "D-Sales Load", "exact")}, []),
    ("executeprocess", body("ExecuteProcess('E-Load', 'pYear', '2026');"), {("calls", "process", "E-Load", "exact")}, []),
    ("runprocess", body("RunProcess('E-Async');"), {("calls", "process", "E-Async", "exact")}, []),
    ("self call skipped", body("ExecuteProcess('P');", name="P"), set(), ["P"]),
    ("dim insert", body("DimensionElementInsert('Product', '', 'P1', 'N');"), {("writes", "dim", "Product", "exact")}, []),
    ("dim component add", body("DimensionElementComponentAdd('Product', 'Total', 'P1', 1);"),
     {("writes", "dim", "Product", "exact")}, []),
    ("hierarchy insert", body("HierarchyElementInsert('Product', 'Brand', '', 'P1', 'N');"),
     {("writes", "dim", "Product", "exact")}, []),
    ("attr put dim is arg 2", body("AttrPutS('Red', 'Product', 'P1', 'Colour');"),
     {("writes", "dim", "Product", "exact")}, ["Red"]),
    ("attr read", body("s = AttrS('Product', 'P1', 'Colour');"), {("reads", "dim", "Product", "exact")}, []),
    ("dimix read", body("IF (DIMIX('Region', vRegion) = 0); ENDIF;"), {("reads", "dim", "Region", "exact")}, []),
    ("elpar in expression", body("n = ELPARN('Region', 'R1') + 1;"), {("reads", "dim", "Region", "exact")}, []),
    ("nested call", body("CellPutN(CellGetN('Rates', 'USD'), 'Sales', 'A');"),
     {("reads", "cube", "Rates", "exact"), ("writes", "cube", "Sales", "exact")}, []),
    ("subset create", body("SubsetCreate('Product', 'S1');"), {("writes", "dim", "Product", "exact")}, []),
    ("view create reads cube", body("ViewCreate('Sales', 'zTemp');"), {("reads", "cube", "Sales", "exact")}, []),
    ("view subset assign", body("ViewSubsetAssign('Sales', 'zTemp', 'Product', 'S1');"),
     {("reads", "cube", "Sales", "exact"), ("reads", "dim", "Product", "exact")}, []),
    ("view zero out writes", body("ViewZeroOut('Sales', 'zTemp');"), {("writes", "cube", "Sales", "exact")}, []),
    ("cube create", body("CubeCreate('New', 'Product', 'Region');"),
     {("writes", "cube", "New", "exact"), ("reads", "dim", "Product", "exact"), ("reads", "dim", "Region", "exact")}, []),
    ("mdx names", body("SubsetCreateByMDX('S', '{TM1SUBSETALL([Product])}');"),
     {("reads", "mdxname", "Product", "exact")}, []),
    ("comment ignored", body("# CellPutN(1, 'Old', 'A');\nCellPutN(1, 'New', 'A');"),
     {("writes", "cube", "New", "exact")}, ["Old"]),
    ("string with semicolon", body("s = 'a;b'; CellPutS(s, 'Notes', 'A');"), {("writes", "cube", "Notes", "exact")}, []),
    ("doubled quote", body("CubeClearData('Bob''s Cube');"), {("writes", "cube", "Bob's Cube", "exact")}, []),
    ("data tab", body(data="CellPutN(vValue, 'Sales', vA);"), {("writes", "cube", "Sales", "exact")}, []),
    ("variable from source unknown", body(data="CellPutN(1, vCube, 'A');", variables=[{"Name": "vCube"}]),
     {("writes", "cube", "*", "unresolved")}, []),
    ("view data source", body(ds={"Type": "TM1CubeView", "dataSourceNameForServer": "Sales",
                                  "dataSourceNameForClient": "Sales", "view": "zExport"}),
     {("reads", "cube", "Sales", "exact")}, []),
    ("subset data source", body(ds={"Type": "TM1DimensionSubset", "dataSourceNameForServer": "Product"}),
     {("reads", "dim", "Product", "exact")}, []),
    ("datasource switched in prolog", body("DatasourceType = 'VIEW'; DatasourceNameForServer = sC; sC = 'x';"
                                           "DatasourceNameForServer = 'Sales';"),
     {("reads", "cube", "Sales", "exact")}, []),
]


@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
def test_snippet(case):
    _, b, expected, absent = case
    found = refs(b)
    missing = expected - found
    assert not missing, f"missing {missing}; found {found}"
    names = {r[2] for r in found}
    for n in absent:
        assert n not in names, f"{n!r} should not be reported; found {found}"


def test_config_lookup_needed_then_resolved():
    b = body("sCube = CellGetS('Sys Config', 'Load', 'Target Cube'); CubeClearData(sCube);")
    a = analyse(b)
    assert ("Sys Config", ("Load", "Target Cube")) in a.lookups_needed
    assert ("writes", "cube", "*", "unresolved") in refs(b)
    resolved = refs(b, {("Sys Config", ("Load", "Target Cube")): "Sales"})
    assert ("writes", "cube", "Sales", "lookup") in resolved


def test_passwords_never_kept_in_datasource():
    a = analyse(body(ds={"Type": "ODBC", "userName": "u", "password": "secret"}))
    assert "password" not in a.datasource and a.datasource["userName"] == "u"


def test_tokenizer_line_numbers():
    toks = tokenize("a = 1;\n\nCellPutN(1, 'C', 'x');")
    assert next(t for t in toks if t.value == "CellPutN").line == 3


def test_value_cap_keeps_analysis_bounded():
    code = "".join(f"IF (p @= '{i}'); s = 'C{i}'; ENDIF;\n" for i in range(200)) + "CubeClearData(s);"
    a = analyse(body(code, params=[P("p")]))
    assert len(a.targets("cube", "writes")) <= 65
