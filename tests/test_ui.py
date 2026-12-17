"""Drive the real pages with NiceGUI's simulated user against two fake TM1 servers."""

import pytest
from nicegui import ui

from tm1_migration import paths
from tm1_migration.core import config, state
from tm1_migration.core import session as session_mod
from tm1_migration.tm1.objects import Ref

from conftest import make_conn
from fake_tm1 import FakeTm1, model


@pytest.fixture
def seeded(tmp_path, monkeypatch, target_fake):
    monkeypatch.setattr(paths, "CONFIG_PATH", tmp_path / "connections.yaml")
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(paths, "CACHE_DIR", tmp_path / "data" / "cache")
    monkeypatch.setattr(paths, "PACKAGES_DIR", tmp_path / "data" / "packages")
    monkeypatch.setattr(paths, "SETTINGS_PATH", tmp_path / "data" / "settings.json")
    monkeypatch.setattr(paths, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(paths, "DEPLOYS_DIR", tmp_path / "data" / "deploys")
    monkeypatch.setattr(paths, "EXEC_LOG", tmp_path / "data" / "logs" / "execution.log")
    src, tgt = make_conn("src", "SA"), make_conn("tgt", "Demo")
    cfg = config.load(paths.CONFIG_PATH)
    cfg.connections, cfg.default = [src, tgt], "src"
    config.save(cfg, paths.CONFIG_PATH)
    fakes = {"src": FakeTm1(model()), "tgt": target_fake}
    real = session_mod.PawSession

    def fake_session(conn, **kw):
        return real(conn, key_provider=lambda _id: "key", transport=fakes[conn.id].transport())

    monkeypatch.setattr(state, "PawSession", fake_session)
    monkeypatch.setattr(state, "_state", None)
    st = state.get_state()
    st.settings.source_conn, st.settings.source_db = "src", "SA"
    st.settings.target_conn, st.settings.target_db = "tgt", "Demo"
    st.settings.control = True
    st.save_settings()
    return tmp_path


def rows_of(user) -> list[dict]:
    grid = user.find(ui.aggrid).elements.pop()
    return grid.options["rowData"]


@pytest.mark.nicegui_main_file("run.py")
async def test_compare_and_package(seeded, user):
    await user.open("/")
    await user.should_see("Use as Source")
    await user.should_see("Use as Target")

    await user.open("/compare")
    assert user.find(ui.splitter).elements, "the tree and the table are in a resizable splitter"
    await user.should_see("Cubes (", retries=40)  # names are read on opening, no button needed
    await user.should_see("Rules (1)")  # only Sales has rules in the fake model

    for side in ("source", "target"):
        light = user.find(marker=f"light-{side}").elements.pop()
        assert light.props.get("data-state") == "ok" and "text-green-600" in light.classes

    user.find(marker="source-tree").trigger("update:selected", Ref.cube("Sales").key)
    await user.should_see("Compared with", retries=80)  # picking an object compares straight away
    names = {r["name"].strip() for r in rows_of(user)}
    assert {"Sales", "Product"} <= names, names
    by_name = {r["name"].strip(): r for r in rows_of(user)}
    statuses = {r["status"] for r in by_name.values()}
    assert "Differs" in statuses, statuses  # the Sales rules differ on the target
    assert "Not compared" not in statuses, statuses

    user.find(marker="connect").click()  # re-read both sides and compare the table again
    await user.should_see("Compared with", retries=60)

    # tick several objects and compare them together
    ticked = [Ref.process("D-Sales Load").key, Ref.process("E-Sales Export").key]
    user.find(marker="source-tree").trigger("update:ticked", ticked + ["group:process"])
    await user.should_see("Compare ticked (2)")
    user.find(marker="compare-ticked").click()
    await user.should_see("D-Sales Load, E-Sales Export", retries=80)
    await user.should_see("Compared with", retries=80)
    exp = [r for r in rows_of(user) if r["name"].strip() == "E-Sales Export" and r["type"] == "Process"]
    assert exp and exp[0]["status"] == "New", exp  # not on the target
    user.find(marker="retry-failed").click()  # nothing failed: says so
    await user.should_see("No rows failed")

    # another tab and back: ticks, rows and status are still there
    await user.open("/packages")
    await user.open("/compare")
    await user.should_see("Compare ticked (2)")
    again = {r["name"].strip() for r in rows_of(user)}
    assert "E-Sales Export" in again, again

    st = state.get_state()
    pkg = st.packages.create("UI package")
    await user.open(f"/packages?id={pkg.id}")
    await user.should_see("UI package")
    await user.should_see("Refresh comparison")
    await user.open("/packages")
    await user.should_see("UI package")
    await user.open("/settings")
    await user.should_see("Exclude patterns")


@pytest.mark.nicegui_main_file("run.py")
async def test_connections_reorder_and_known_issues(seeded, user):
    await user.open("/")
    await user.should_see("Drag a card")
    st = state.get_state()
    # drag tgt onto src: tgt moves first, and the order is saved
    user.find(marker="conn-tgt").trigger("dragstart")
    user.find(marker="conn-src").trigger("drop.prevent")
    assert [c.id for c in st.config.connections] == ["tgt", "src"]
    assert [c.id for c in config.load(paths.CONFIG_PATH).connections] == ["tgt", "src"]

    await user.open("/settings")
    await user.should_see("Known v11 to v12 issues")
    await user.should_see("}CubeProperties", retries=5)
    area = [t for t in user.find(ui.textarea).elements if "ExecuteCommand" in (t.value or "")].pop()
    area.set_value("cube | }CubeProperties | block | gone\nbogus line")
    user.find(marker="save-issues").click()
    await user.should_see("Not saved")
    area.set_value("cube | }CubeProperties | block | gone\nfunction | ExecuteCommand | warn")
    user.find(marker="save-issues").click()
    await user.should_see("Saved 2 issue(s)")
    assert state.get_state().settings.v12_issues[1] == "function | ExecuteCommand | warn"


@pytest.mark.nicegui_main_file("run.py")
async def test_deploy_tab_dry_run_and_deploy(seeded, user, target_fake, monkeypatch):
    st = state.get_state()
    src = st.inventory("src", "SA")
    await st.session("src").login()
    await src.connect()
    pkg = st.packages.create("Deploy me")
    pkg.target.conn, pkg.target.database = "tgt", "Demo"
    st.packages.add(pkg, [{"obj": await src.get(Ref.process("E-Sales Export")), "reason": "selected", "via": []}])
    await user.open(f"/packages?id={pkg.id}")
    await user.should_see("Deploy to Target")
    ticked: list[dict] = []

    async def selected(self):
        return ticked

    monkeypatch.setattr(ui.aggrid, "get_selected_rows", selected)
    user.find(marker="dry-run").click()  # nothing ticked: nothing happens but a prompt
    await user.should_see("Tick the items to deploy first")
    ticked.append({"ref": Ref.process("E-Sales Export").key})
    user.find(marker="dry-run").click()
    await user.should_see("Dry run: 1 ticked: 1 item(s) to deploy", retries=60)
    assert not target_fake.writes

    user.find(marker="deploy").click()  # not marked Allow deploy: refused
    await user.should_see("not marked Allow deploy", retries=20)
    assert not target_fake.writes

    tgt = st.config.get("tgt")
    st.config.upsert(tgt.model_copy(update={"allow_deploy": True}))
    user.find(marker="deploy").click()
    await user.should_see("Check before deploying", retries=60)
    user.find(marker="deploy-now").click()
    await user.should_see("Deploy result", retries=60)
    assert user.find(marker="download-log").elements
    user.find(marker="deploy-logs").click()
    await user.should_see("Deploy logs: Deploy me")
    assert "E-Sales Export" in target_fake.m["processes"]
    assert st.packages.load(pkg.id).history[-2]["event"] == "deployed"


@pytest.mark.nicegui_main_file("run.py")
async def test_refresh_reads_the_source_again_and_the_log_is_shown(seeded, user):
    st = state.get_state()
    st.settings.max_members = 1  # the package copy of Product is only counted
    st.save_settings()
    src = st.inventory("src", "SA")
    await st.session("src").login()
    await src.connect()
    pkg = st.packages.create("Refresh me")
    pkg.target.conn, pkg.target.database = "tgt", "Demo"
    pkg.source.conn, pkg.source.database = "src", "SA"
    st.packages.add(pkg, [{"obj": await src.get(Ref.dim("Product")), "reason": "selected", "via": []}])
    frozen = st.packages.frozen(pkg, Ref.dim("Product").key)
    assert any("Truncated" in h for h in frozen["body"]["Hierarchies"].values())

    st.settings.max_members = 1000  # raised: Refresh comparison reads the Source again at the new limit
    st.save_settings()
    st.inventory("src", "SA").max_members = 1000
    await user.open(f"/packages?id={pkg.id}")
    user.find(marker="refresh-compare").click()
    await user.should_see("were updated in the package", retries=60)
    frozen = st.packages.frozen(pkg, Ref.dim("Product").key)
    assert not any("Truncated" in h for h in frozen["body"]["Hierarchies"].values())

    import logging

    logging.getLogger("tm1_migration.test").warning("hello from the test")
    await user.open("/settings")
    await user.should_see("Execution log")
    user.find(marker="exec-log-refresh").click()
    code = user.find(marker="exec-log").elements.pop()
    assert "refresh comparison" in code.content or "hello from the test" in code.content
