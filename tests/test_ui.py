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
    await user.should_see("Click Connect")
    assert user.find(ui.splitter).elements, "the tree and the table are in a resizable splitter"
    user.find(marker="connect").click()
    await user.should_see("Cubes (", retries=40)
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

    user.find(marker="compare").click()  # the button compares again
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

    st = state.get_state()
    pkg = st.packages.create("UI package")
    await user.open(f"/packages?id={pkg.id}")
    await user.should_see("UI package")
    await user.should_see("Re-compare all")
    await user.open("/packages")
    await user.should_see("UI package")
    await user.open("/settings")
    await user.should_see("Exclude patterns")
