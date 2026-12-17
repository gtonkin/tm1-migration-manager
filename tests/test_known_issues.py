"""Known v11-to-v12 issues: parsing the Settings lines and stopping deploys to a v12 Target."""

import pytest

from tm1_migration.compare import engine
from tm1_migration.core import known_issues
from tm1_migration.tm1.objects import Ref


@pytest.fixture(autouse=True)
def defaults():
    known_issues.set_active(None)
    yield
    known_issues.set_active(None)


def proc(code: str) -> dict:
    return {"ref": Ref.process("P").key, "body": {"PrologProcedure": code, "MetadataProcedure": "",
                                                  "DataProcedure": "", "EpilogProcedure": ""}}


def test_parse_lines_and_errors():
    issues, bad = known_issues.parse(["# comment", "cube | }Stats* | block | monitor cubes",
                                      "dim | Old Dim", "function | X | maybe", "nonsense"])
    assert [(i.type, i.name, i.action) for i in issues] == [("cube", "}Stats*", "block"),
                                                           ("dimension", "Old Dim", "block")]
    assert len(bad) == 2
    assert issues[0].matches("}StatsByCube") and issues[1].matches("old dim")


def test_defaults_round_trip():
    issues, bad = known_issues.parse(known_issues.default_lines())
    assert not bad and issues == known_issues.DEFAULTS
    names = {i.name for i in issues}
    assert {"ExecuteCommand", "SaveDataAll", "CubeUnload", "}CubeProperties"} <= names


def test_function_hits_ignore_comments_and_lookalikes():
    code = "# ExecuteCommand('x', 0);\nsExecuteCommand = 1;\nCubeSaveData( 'Sales' );\n"
    assert [i.name for i in known_issues.function_hits(code)] == ["CubeSaveData"]


def test_process_with_unsupported_functions_migrates_with_a_warning_per_function():
    src = proc("ExecuteCommand('cmd /c dir', 1);\n# SaveDataAll;\nSaveDataAll;\nSaveDataAll();\nExecuteCommand('y', 0);")
    res = engine.compare(Ref.process("P"), src, None, target_version="12.5.3")
    assert res.status == "New" and res.action == "Add"  # still migrates (George, 2026-12-16)
    texts = [f.text for f in res.findings if f.text.startswith("v12:")]
    assert len(texts) == 2, texts
    assert texts[0].startswith("v12: ExecuteCommand is not supported on v12 (2 uses: Prolog line 1, Prolog line 5)")
    assert texts[1].startswith("v12: SaveDataAll is not supported on v12 (2 uses: Prolog line 3, Prolog line 4)")
    assert all(f.level == "warning" for f in res.findings if f.text.startswith("v12:"))
    assert not [f for f in engine.compare(Ref.process("P"), src, None, target_version="11.8.02300.4").findings
                if f.text.startswith("v12:")]


def test_function_block_lines_still_only_warn():
    known_issues.set_active(["function | ExecuteCommand | block"])
    res = engine.compare(Ref.process("P"), proc("ExecuteCommand('x', 0);"), proc(""), target_version="12.1")
    assert res.action == "Overwrite"


def test_missing_control_cube_blocks_cube_rules_and_views():
    for ref in (Ref.cube("}CubeProperties"), Ref.rules("}CubeProperties"), Ref.view("}CubeProperties", "V")):
        body = {"Dimensions": ["}Cubes", "}CubeProperties"]} if ref.type == "cube" else {"Rules": "x"}
        res = engine.compare(ref, {"ref": ref.key, "body": body}, None, target_version="12.0.0")
        assert res.action == engine.NOT_ON_V12, ref


def test_warn_issue_keeps_the_deploy():
    known_issues.set_active(["function | ODBCOutput | warn | use the connector"])
    src = proc("ODBCOutput('src', 'insert');\nExecuteCommand('x',0);")
    res = engine.compare(Ref.process("P"), src, proc(""), target_version="12.1")
    assert res.action == "Overwrite"  # ExecuteCommand is not on the edited list
    assert any(f.text == "v12: ODBCOutput is not supported on v12 (1 use: Prolog line 1): use the connector"
               for f in res.findings)
